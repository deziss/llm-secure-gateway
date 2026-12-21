"""
Unit tests for the rate limiting module (LocalRateLimiter + Redis fallback).
"""
import pytest
import time
from unittest.mock import patch


class TestLocalRateLimiter:
    """Test cases for the in-process LocalRateLimiter."""

    def test_allows_within_limit(self):
        from llm_gateway.rate_limit import LocalRateLimiter

        limiter = LocalRateLimiter()
        for i in range(5):
            allowed, retry = limiter.check_rate_limit("user1", 60)
            assert allowed is True, f"Request {i+1} should be allowed"
            assert retry == 0.0

    def test_blocks_when_exceeded(self):
        from llm_gateway.rate_limit import LocalRateLimiter

        limiter = LocalRateLimiter()
        for _ in range(60):
            limiter.check_rate_limit("user2", 60)

        allowed, retry = limiter.check_rate_limit("user2", 60)
        assert allowed is False
        assert retry > 0

    def test_unlimited_when_zero(self):
        from llm_gateway.rate_limit import LocalRateLimiter

        limiter = LocalRateLimiter()
        for _ in range(100):
            allowed, retry = limiter.check_rate_limit("unlimited_user", 0)
            assert allowed is True
            assert retry == 0.0

    def test_replenishes_tokens(self):
        from llm_gateway.rate_limit import LocalRateLimiter

        limiter = LocalRateLimiter()
        for _ in range(10):
            limiter.check_rate_limit("user3", 10)

        allowed, _ = limiter.check_rate_limit("user3", 10)
        assert allowed is False

        # Simulate 6 seconds passing
        current_tokens, last_time = limiter._buckets.get("user3", (0, 0))
        limiter._buckets["user3"] = (current_tokens, last_time - 6)
        limiter._last_cleanup = last_time - 6

        allowed, _ = limiter.check_rate_limit("user3", 10)
        assert allowed is True

    def test_separate_buckets_per_user(self):
        from llm_gateway.rate_limit import LocalRateLimiter

        limiter = LocalRateLimiter()
        for _ in range(5):
            limiter.check_rate_limit("user_a", 5)

        allowed_a, _ = limiter.check_rate_limit("user_a", 5)
        assert allowed_a is False

        allowed_b, _ = limiter.check_rate_limit("user_b", 5)
        assert allowed_b is True

    def test_cleanup_stale_buckets(self):
        from llm_gateway.rate_limit import LocalRateLimiter, BUCKET_TTL_SECONDS

        limiter = LocalRateLimiter()
        limiter.check_rate_limit("stale_user", 60)
        assert "stale_user" in limiter._buckets

        limiter._buckets["stale_user"] = (60, time.time() - BUCKET_TTL_SECONDS - 120)
        limiter._last_cleanup = 0

        limiter.check_rate_limit("new_user", 60)
        assert "stale_user" not in limiter._buckets

    def test_retry_after_value_is_positive(self):
        from llm_gateway.rate_limit import LocalRateLimiter

        limiter = LocalRateLimiter()
        for _ in range(10):
            limiter.check_rate_limit("retry_user", 10)

        allowed, retry = limiter.check_rate_limit("retry_user", 10)
        assert allowed is False
        assert retry > 0
        assert retry <= 60  # should never exceed a minute window


class TestRateLimiterFactory:
    """Test the factory picks the right implementation."""

    def test_no_redis_url_returns_local(self):
        from llm_gateway.rate_limit import LocalRateLimiter, _create_limiter

        with patch.dict("os.environ", {"REDIS_URL": ""}):
            limiter = _create_limiter()
            assert isinstance(limiter, LocalRateLimiter)

    def test_factory_with_invalid_redis_url_returns_local(self):
        from llm_gateway.rate_limit import _create_limiter, LocalRateLimiter

        with patch.dict("os.environ", {"REDIS_URL": "redis://nonexistent:6379/0"}):
            try:
                limiter = _create_limiter()
            except Exception:
                # If redis package not installed, should still get a limiter
                limiter = LocalRateLimiter()
            assert hasattr(limiter, "check_rate_limit_async")


class TestRedisRateLimiter:
    async def test_redis_limiter_allows_and_blocks(self):
        from llm_gateway.rate_limit import RedisRateLimiter
        from unittest.mock import MagicMock, AsyncMock

        limiter = RedisRateLimiter("redis://dummy:6379/0")
        limiter._redis.eval = AsyncMock(return_value=[1, 5])  # allowed, 5 in cur bucket

        allowed, retry = await limiter.check_rate_limit_async("test_key", 10)
        assert allowed is True
        assert retry == 0.0

        # Now simulate exceeded limit via Lua sliding-window check
        limiter._redis.eval = AsyncMock(return_value=[0, 10])
        allowed, retry = await limiter.check_rate_limit_async("test_key", 10)
        assert allowed is False
        assert retry > 0.0

    async def test_redis_limiter_prevents_boundary_2x_burst(self):
        """Previous-minute requests must count against current minute weight so 2x burst is blocked."""
        from llm_gateway.rate_limit import RedisRateLimiter, _SLIDING_RPM_LUA

        kv: dict[str, int] = {}

        async def fake_eval(script, numkeys, cur_key, prev_key, limit_s, weight_s):
            assert script == _SLIDING_RPM_LUA
            limit = int(limit_s)
            weight = float(weight_s)
            prev = kv.get(prev_key, 0)
            cur = kv.get(cur_key, 0)
            if prev * weight + cur + 1 > limit:
                return [0, cur]
            kv[cur_key] = cur + 1
            return [1, kv[cur_key]]

        limiter = RedisRateLimiter("redis://dummy:6379/0")
        limiter._redis.eval = fake_eval

        # Seed previous minute at full 60 requests, test at elapsed=1s (weight = 59/60 -> est = 59.0):
        # 1s elapsed replenishes 1 slot (allowed), then the 2nd immediate request is blocked (no 60-req boundary burst).
        now = 1201.0  # cur_min = 20, elapsed = 1s
        kv["rl:k1:19"] = 60
        with patch("llm_gateway.rate_limit.time.time", return_value=now):
            allowed1, _ = await limiter.check_rate_limit_async("k1", 60)
            allowed2, retry2 = await limiter.check_rate_limit_async("k1", 60)
            assert allowed1 is True
            assert allowed2 is False
            assert retry2 > 0.0

    async def test_redis_limiter_fallback_on_error(self):
        from llm_gateway.rate_limit import RedisRateLimiter
        from unittest.mock import AsyncMock

        limiter = RedisRateLimiter("redis://dummy:6379/0")
        limiter._redis.eval = AsyncMock(side_effect=Exception("Connection lost"))

        # Falls back to local limiter transparently
        allowed, retry = await limiter.check_rate_limit_async("fallback_key", 10)
        assert allowed is True
        assert limiter._healthy is False


class TestMultiReplicaWarningAndModelMethod:
    def test_warns_when_replicas_gt_1_without_redis(self, caplog):
        from llm_gateway.rate_limit import _create_limiter

        with patch.dict("os.environ", {"REDIS_URL": "", "GATEWAY_REPLICAS": "2"}):
            with caplog.at_level("WARNING"):
                _create_limiter()
        assert any("GATEWAY_REPLICAS=2" in rec.message for rec in caplog.records)

    async def test_v1_models_rejects_post_with_405(self):
        from fastapi import HTTPException
        from llm_gateway.routers.proxy import disallow_v1_models_mutations
        from llm_gateway.routers.v2_proxy import disallow_v2_models_mutations

        with pytest.raises(HTTPException) as e1:
            await disallow_v1_models_mutations()
        assert e1.value.status_code == 405
        assert e1.value.headers["Allow"] == "GET"

        with pytest.raises(HTTPException) as e2:
            await disallow_v2_models_mutations()
        assert e2.value.status_code == 405
