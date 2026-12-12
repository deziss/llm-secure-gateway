"""Unit tests for proxy_helpers.py"""
import pytest
from unittest.mock import MagicMock, AsyncMock, patch
from fastapi import HTTPException


# ---------------------------------------------------------------------------
# get_owner_id_from_request
# ---------------------------------------------------------------------------

class TestGetOwnerIdFromRequest:
    def _make_request(self, user=None):
        req = MagicMock()
        req.state = MagicMock()
        req.state.user = user
        return req

    def test_api_key_user(self):
        from llm_gateway.proxy_helpers import get_owner_id_from_request

        # APIKey has owner_id (plain FK string) — NOT the lazy 'owner' relationship
        user = MagicMock(spec=["owner_id"])
        user.owner_id = "user:alice"
        req = self._make_request(user)

        owner_id, is_admin = get_owner_id_from_request(req)
        assert owner_id == "user:alice"
        assert is_admin is False

    def test_admin_ui_user(self):
        from llm_gateway.proxy_helpers import get_owner_id_from_request
        import uuid

        uid = uuid.uuid4()
        user = MagicMock(spec=["role", "id"])
        user.role = "admin"
        user.id = uid
        req = self._make_request(user)

        owner_id, is_admin = get_owner_id_from_request(req)
        assert owner_id == str(uid)
        assert is_admin is True

    def test_manager_ui_user(self):
        from llm_gateway.proxy_helpers import get_owner_id_from_request
        import uuid

        user = MagicMock(spec=["role", "id"])
        user.role = "manager"
        user.id = uuid.uuid4()
        req = self._make_request(user)

        _, is_admin = get_owner_id_from_request(req)
        assert is_admin is True

    def test_developer_ui_user_not_admin(self):
        from llm_gateway.proxy_helpers import get_owner_id_from_request
        import uuid

        user = MagicMock(spec=["role", "id"])
        user.role = "developer"
        user.id = uuid.uuid4()
        req = self._make_request(user)

        _, is_admin = get_owner_id_from_request(req)
        assert is_admin is False

    def test_spiffe_user(self):
        from llm_gateway.proxy_helpers import get_owner_id_from_request

        user = {"spiffe_id": "spiffe://trust/svc/my-service"}
        req = self._make_request(user)

        owner_id, is_admin = get_owner_id_from_request(req)
        assert owner_id == "spiffe://trust/svc/my-service"
        assert is_admin is False

    def test_no_user_returns_anonymous(self):
        from llm_gateway.proxy_helpers import get_owner_id_from_request

        req = self._make_request(user=None)
        owner_id, is_admin = get_owner_id_from_request(req)
        assert owner_id == "anonymous"
        assert is_admin is False


# ---------------------------------------------------------------------------
# apply_rate_limit
# ---------------------------------------------------------------------------

class TestApplyRateLimit:
    def _make_request(self, key_hash="hash123", rate_limit_rpm=60):
        user = MagicMock()
        user.rate_limit_rpm = rate_limit_rpm
        user.key_hash = key_hash
        req = MagicMock()
        req.state = MagicMock()
        req.state.user = user
        return req

    async def test_allows_when_under_limit(self):
        from llm_gateway.proxy_helpers import apply_rate_limit
        from llm_gateway.rate_limit import LocalRateLimiter

        limiter = LocalRateLimiter()
        with patch("llm_gateway.proxy_helpers.get_rate_limiter", return_value=limiter):
            req = self._make_request(rate_limit_rpm=60)
            # Should not raise
            await apply_rate_limit(req)

    async def test_raises_429_when_exceeded(self):
        from llm_gateway.proxy_helpers import apply_rate_limit
        from llm_gateway.rate_limit import LocalRateLimiter

        limiter = LocalRateLimiter()
        for _ in range(60):
            limiter.check_rate_limit("exhaust_key", 60)

        user = MagicMock()
        user.rate_limit_rpm = 60
        user.key_hash = "exhaust_key"
        req = MagicMock()
        req.state.user = user

        with patch("llm_gateway.proxy_helpers.get_rate_limiter", return_value=limiter):
            with pytest.raises(HTTPException) as exc_info:
                await apply_rate_limit(req)
            assert exc_info.value.status_code == 429

    async def test_429_includes_retry_after_header(self):
        from llm_gateway.proxy_helpers import apply_rate_limit
        from llm_gateway.rate_limit import LocalRateLimiter

        limiter = LocalRateLimiter()
        for _ in range(10):
            limiter.check_rate_limit("retry_key", 10)

        user = MagicMock()
        user.rate_limit_rpm = 10
        user.key_hash = "retry_key"
        req = MagicMock()
        req.state.user = user

        with patch("llm_gateway.proxy_helpers.get_rate_limiter", return_value=limiter):
            with pytest.raises(HTTPException) as exc_info:
                await apply_rate_limit(req)
            assert exc_info.value.status_code == 429
            assert "Retry-After" in exc_info.value.headers

    async def test_no_user_does_not_raise(self):
        from llm_gateway.proxy_helpers import apply_rate_limit

        req = MagicMock()
        req.state = MagicMock(spec=[])  # no 'user' attr
        await apply_rate_limit(req)

    async def test_none_rpm_defaults_to_60(self):
        from llm_gateway.proxy_helpers import apply_rate_limit
        from llm_gateway.rate_limit import LocalRateLimiter

        limiter = LocalRateLimiter()
        user = MagicMock()
        user.rate_limit_rpm = None
        user.key_hash = "none_rpm_key"
        req = MagicMock()
        req.state.user = user

        with patch("llm_gateway.proxy_helpers.get_rate_limiter", return_value=limiter):
            await apply_rate_limit(req)


# ---------------------------------------------------------------------------
# check_owner_permissions
# ---------------------------------------------------------------------------

class TestCheckOwnerPermissions:
    def _make_backend(self, allowed_endpoints=None, name="test-backend"):
        backend = MagicMock()
        backend.name = name
        backend.allowed_endpoints = allowed_endpoints if allowed_endpoints is not None else ["v1/chat/completions"]
        return backend

    def _make_session(self, perms):
        session = AsyncMock()
        result = MagicMock()
        result.scalars.return_value.all.return_value = perms
        session.execute = AsyncMock(return_value=result)
        return session

    @pytest.mark.asyncio
    async def test_allows_with_wildcard_model(self):
        from llm_gateway.proxy_helpers import check_owner_permissions
        from llm_gateway.models import OwnerPermission

        perm = MagicMock(spec=OwnerPermission)
        perm.allowed_models = ["*"]

        session = self._make_session([perm])
        backend = self._make_backend()

        await check_owner_permissions(session, "user:alice", backend, "v1/chat/completions", "llama3")

    @pytest.mark.asyncio
    async def test_raises_403_no_permission_row(self):
        from llm_gateway.proxy_helpers import check_owner_permissions

        session = self._make_session([])
        backend = self._make_backend()

        with pytest.raises(HTTPException) as exc:
            await check_owner_permissions(session, "user:alice", backend, "v1/chat/completions", "llama3")
        assert exc.value.status_code == 403
        assert exc.value.detail["error"]["code"] == "backend_not_allowed"
        assert "no permissions" in exc.value.detail["error"]["message"]

    @pytest.mark.asyncio
    async def test_raises_403_model_not_allowed(self):
        from llm_gateway.proxy_helpers import check_owner_permissions
        from llm_gateway.models import OwnerPermission

        perm = MagicMock(spec=OwnerPermission)
        perm.allowed_models = ["mistral:latest"]

        session = self._make_session([perm])
        backend = self._make_backend()

        with pytest.raises(HTTPException) as exc:
            await check_owner_permissions(session, "user:alice", backend, "v1/chat/completions", "llama3")
        assert exc.value.status_code == 403
        assert exc.value.detail["error"]["code"] == "model_not_allowed"

    @pytest.mark.asyncio
    async def test_raises_403_endpoint_blocked_by_backend(self):
        """Backend-level allowed_endpoints whitelist still enforced (different from owner perms)."""
        from llm_gateway.proxy_helpers import check_owner_permissions
        from llm_gateway.models import OwnerPermission

        perm = MagicMock(spec=OwnerPermission)
        perm.allowed_models = ["*"]

        session = self._make_session([perm])
        backend = self._make_backend(allowed_endpoints=["v1/chat/completions"])

        with pytest.raises(HTTPException) as exc:
            await check_owner_permissions(session, "user:alice", backend, "api/delete", None)
        assert exc.value.status_code == 403
        assert exc.value.detail["error"]["code"] == "endpoint_not_allowed"
        assert "not allowed" in exc.value.detail["error"]["message"]

    @pytest.mark.asyncio
    async def test_raises_403_empty_backend_allowed_endpoints(self):
        from llm_gateway.proxy_helpers import check_owner_permissions

        session = self._make_session([])
        backend = self._make_backend(allowed_endpoints=[])

        with pytest.raises(HTTPException) as exc:
            await check_owner_permissions(session, "user:alice", backend, "v1/chat/completions", None)
        assert exc.value.status_code == 403
        assert exc.value.detail["error"]["code"] == "endpoint_not_allowed"
        assert "No endpoints" in exc.value.detail["error"]["message"]

    @pytest.mark.asyncio
    async def test_allows_specific_model_permission(self):
        from llm_gateway.proxy_helpers import check_owner_permissions
        from llm_gateway.models import OwnerPermission

        perm = MagicMock(spec=OwnerPermission)
        perm.allowed_models = ["llama3:latest"]

        session = self._make_session([perm])
        backend = self._make_backend()

        # Should not raise
        await check_owner_permissions(session, "user:alice", backend, "v1/chat/completions", "llama3:latest")

    @pytest.mark.asyncio
    async def test_owner_allowed_endpoints_no_longer_enforced(self):
        """Owner-level allowed_endpoints is deprecated. Endpoint auth is via API key scopes."""
        from llm_gateway.proxy_helpers import check_owner_permissions
        from llm_gateway.models import OwnerPermission

        perm = MagicMock(spec=OwnerPermission)
        perm.allowed_models = ["*"]
        perm.allowed_endpoints = ["/api/embeddings"]  # restricted — would have blocked before

        session = self._make_session([perm])
        backend = self._make_backend(allowed_endpoints=["*"])

        # Should NOT raise — owner endpoint field is no longer enforced
        await check_owner_permissions(session, "user:alice", backend, "v1/chat/completions", "llama3")


# ---------------------------------------------------------------------------
# try_backend_with_fallback & ReadError handling
# ---------------------------------------------------------------------------

class TestTryBackendReadErrorHandling:
    @pytest.mark.asyncio
    async def test_recovers_from_read_error_on_retry(self):
        """When attempt 1 raises httpx.ReadError (e.g. stale keepalive closed by server),
        the gateway evicts the dead client and attempt 2 succeeds."""
        import httpx
        from llm_gateway.proxy_helpers import try_backend_with_fallback, _backend_clients

        backend = MagicMock()
        backend.base_url = "http://backend-test:8000"
        backend.fallback_urls = []
        backend.name = "vllm-test"

        mock_resp = AsyncMock()
        mock_resp.status_code = 200

        # Simulate attempt 1 raising httpx.ReadError, attempt 2 returning 200
        mock_client = AsyncMock()
        mock_client.build_request = MagicMock(return_value=MagicMock())
        mock_client.send = AsyncMock(side_effect=[
            httpx.ReadError("Connection closed before response headers received"),
            mock_resp,
        ])
        mock_client.is_closed = False

        with patch("llm_gateway.proxy_helpers._get_client", return_value=mock_client):
            with patch("llm_gateway.proxy_helpers._reset_client", new_callable=AsyncMock) as mock_reset:
                r, used_url, _ = await try_backend_with_fallback(
                    backend, "v1/chat/completions", "POST", {}, {"model": "qwen"}, None,
                    enable_retry=False
                )
                assert r.status_code == 200
                assert used_url == "http://backend-test:8000"
                assert mock_client.send.call_count == 2
                assert mock_reset.call_count == 1
                mock_reset.assert_awaited_with("http://backend-test:8000")

    @pytest.mark.asyncio
    async def test_read_error_exhausts_and_raises(self):
        """When all attempts raise httpx.ReadError, records circuit failure and raises ReadError."""
        import httpx
        import time
        from llm_gateway.proxy_helpers import try_backend_with_fallback, _circuit_breaker

        backend = MagicMock()
        backend.base_url = "http://backend-failing:8000"
        backend.fallback_urls = []
        backend.name = "vllm-failing"

        mock_client = AsyncMock()
        mock_client.build_request = MagicMock(return_value=MagicMock())
        mock_client.send = AsyncMock(side_effect=httpx.ReadError("Broken pipe"))
        mock_client.is_closed = False

        with patch("llm_gateway.proxy_helpers._get_client", return_value=mock_client):
            with patch("llm_gateway.proxy_helpers._reset_client", new_callable=AsyncMock) as mock_reset:
                with pytest.raises(httpx.ReadError):
                    await try_backend_with_fallback(
                        backend, "v1/chat/completions", "POST", {}, {"model": "qwen"}, None,
                        enable_retry=False
                    )
                assert mock_client.send.call_count == 2
                assert mock_reset.call_count == 2

    @pytest.mark.asyncio
    async def test_reset_client_closes_and_removes(self):
        """_reset_client closes and removes client from pooled dictionary."""
        from llm_gateway.proxy_helpers import _backend_clients, _reset_client

        mock_client = AsyncMock()
        mock_client.is_closed = False
        _backend_clients["http://test-pool:8000"] = mock_client

        await _reset_client("http://test-pool:8000")
        assert "http://test-pool:8000" not in _backend_clients
        assert mock_client.aclose.called

    def test_normalize_backend_payload(self):
        """normalize_backend_payload translates reasoning_effort dialects between vLLM and OpenAI."""
        from llm_gateway.proxy_helpers import normalize_backend_payload

        # vLLM converts 'high' -> 'xhigh'
        vllm_body = {"model": "qwen3.8-flash-next", "reasoning_effort": "high", "temperature": 0.1}
        normalized = normalize_backend_payload(vllm_body, "vllm")
        assert normalized["reasoning_effort"] == "xhigh"
        assert vllm_body["reasoning_effort"] == "high"  # original untouched

        # vLLM preserves 'medium', 'low', 'xhigh'
        assert normalize_backend_payload({"reasoning_effort": "medium"}, "vllm")["reasoning_effort"] == "medium"
        assert normalize_backend_payload({"reasoning_effort": "low"}, "vllm")["reasoning_effort"] == "low"
        assert normalize_backend_payload({"reasoning_effort": "xhigh"}, "vllm")["reasoning_effort"] == "xhigh"

        # OpenAI converts 'xhigh' -> 'high'
        assert normalize_backend_payload({"reasoning_effort": "xhigh"}, "openai")["reasoning_effort"] == "high"
        assert normalize_backend_payload({"reasoning_effort": "high"}, "openai")["reasoning_effort"] == "high"

        # Non-dict or missing reasoning_effort is safe
        assert normalize_backend_payload(None, "vllm") is None
        assert normalize_backend_payload({"model": "gpt-4"}, "vllm") == {"model": "gpt-4"}

    @pytest.mark.asyncio
    async def test_all_circuits_open_forces_probe_and_does_not_raise_none(self):
        """When all candidate URLs are in open circuit breaker state, it forces a probe attempt

        instead of skipping all URLs and raising None (which triggers TypeError).
        """
        import httpx
        import time
        from llm_gateway.proxy_helpers import try_backend_with_fallback, _circuit_breaker

        backend = MagicMock()
        backend.base_url = "http://open-backend:8000"
        backend.fallback_urls = []
        backend.name = "vllm-open"

        # Trip the circuit breaker for this URL
        c = _circuit_breaker._get(backend.base_url)
        c["state"] = "open"
        c["failures"] = 10
        c["last_failure"] = time.time()  # recent, within RECOVERY_TIMEOUT

        mock_resp = MagicMock()
        mock_resp.status_code = 200

        mock_client = AsyncMock()
        mock_client.build_request = MagicMock(return_value=MagicMock())
        mock_client.send = AsyncMock(return_value=mock_resp)
        mock_client.is_closed = False

        with patch("llm_gateway.proxy_helpers._get_client", return_value=mock_client):
            resp, used_url, _ = await try_backend_with_fallback(
                backend, "v1/chat/completions", "POST", {}, {"model": "test"}, None
            )
            assert resp.status_code == 200
            assert used_url == "http://open-backend:8000"
            assert mock_client.send.call_count == 1
            # Probe succeeded, so circuit is reset
            assert _circuit_breaker._get(backend.base_url)["state"] == "closed"

    @pytest.mark.asyncio
    async def test_empty_urls_raises_connect_error(self):
        """When backend has no URLs, raises httpx.ConnectError rather than None/TypeError."""
        import httpx
        from llm_gateway.proxy_helpers import try_backend_with_fallback

        backend = MagicMock()
        backend.base_url = ""
        backend.fallback_urls = []
        backend.name = "empty-backend"

        with pytest.raises(httpx.ConnectError) as exc_info:
            await try_backend_with_fallback(
                backend, "v1/chat/completions", "POST", {}, {"model": "test"}, None
            )
        assert "No healthy upstream URLs" in str(exc_info.value)


# ---------------------------------------------------------------------------
# Circuit breaker: env config, half-open single probe (gap fixes)
# ---------------------------------------------------------------------------

class TestCircuitBreakerConfig:
    def test_env_config_respected(self, monkeypatch):
        """FAILURE_THRESHOLD / RECOVERY_TIMEOUT are read from env at construction."""
        from llm_gateway.proxy_helpers import CircuitBreaker

        monkeypatch.setenv("CIRCUIT_BREAKER_FAILURE_THRESHOLD", "2")
        monkeypatch.setenv("CIRCUIT_BREAKER_RECOVERY_TIMEOUT", "1.5")
        cb = CircuitBreaker()
        assert cb.FAILURE_THRESHOLD == 2
        assert cb.RECOVERY_TIMEOUT == 1.5

    def test_defaults_when_env_unset(self, monkeypatch):
        from llm_gateway.proxy_helpers import CircuitBreaker

        monkeypatch.delenv("CIRCUIT_BREAKER_FAILURE_THRESHOLD", raising=False)
        monkeypatch.delenv("CIRCUIT_BREAKER_RECOVERY_TIMEOUT", raising=False)
        cb = CircuitBreaker()
        assert cb.FAILURE_THRESHOLD == 5
        assert cb.RECOVERY_TIMEOUT == 30

    def test_get_failure_counts(self):
        from llm_gateway.proxy_helpers import CircuitBreaker

        cb = CircuitBreaker()
        cb.record_failure("http://a:11434")
        cb.record_failure("http://a:11434")
        counts = cb.get_failure_counts()
        assert counts["http://a:11434"] == 2
        # get_status() shape unchanged: {url: state-string}
        assert cb.get_status()["http://a:11434"] == "closed"


class TestCircuitBreakerHalfOpenProbe:
    def _make_cb(self):
        from llm_gateway.proxy_helpers import CircuitBreaker

        cb = CircuitBreaker()
        cb.FAILURE_THRESHOLD = 1
        cb.RECOVERY_TIMEOUT = 0.05
        return cb

    def test_half_open_admits_single_probe(self):
        """After recovery window, only ONE caller may probe; others see open."""
        import time

        cb = self._make_cb()
        url = "http://half:11434"
        cb.record_failure(url)
        assert cb.is_open(url) is True
        time.sleep(0.06)
        # First caller transitions to half-open and is admitted (probe slot taken)
        assert cb.is_open(url) is False
        # Second concurrent caller must be blocked (no stampede)
        assert cb.is_open(url) is True

    def test_probe_success_closes_and_clears(self):
        cb = self._make_cb()
        url = "http://half:11434"
        cb.record_failure(url)
        cb._circuits[url]["last_failure"] = 0.0  # pretend recovery elapsed
        assert cb.is_open(url) is False  # probe admitted
        cb.record_success(url)
        assert cb._circuits[url]["state"] == "closed"
        assert url not in cb._probe_in_flight
        assert cb.is_open(url) is False

    def test_probe_failure_reopens_and_clears(self):
        import time

        cb = self._make_cb()
        url = "http://half:11434"
        cb.record_failure(url)
        cb._circuits[url]["last_failure"] = 0.0
        assert cb.is_open(url) is False  # probe admitted
        assert cb._probe_in_flight.get(url) is True
        cb.record_failure(url)  # failed probe re-opens even below threshold
        assert cb._circuits[url]["state"] == "open"
        assert url not in cb._probe_in_flight  # slot freed — no deadlock
        # After the next recovery window a fresh probe is admissible again
        time.sleep(0.06)
        assert cb.is_open(url) is False

    def test_stale_probe_times_out_no_deadlock(self):
        """A probe abandoned without record_* must not block forever."""
        cb = self._make_cb()
        url = "http://half:11434"
        cb.record_failure(url)
        cb._circuits[url]["last_failure"] = 0.0
        assert cb.is_open(url) is False  # probe admitted, then "abandoned"
        assert cb.is_open(url) is True  # held for now
        # Age the probe past RECOVERY_TIMEOUT via timestamp backdating
        cb._probe_started[url] -= 1.0
        assert cb.is_open(url) is False  # stale probe released, re-admitted

    def test_release_probe_frees_slot(self):
        cb = self._make_cb()
        url = "http://half:11434"
        cb.record_failure(url)
        cb._circuits[url]["last_failure"] = 0.0
        assert cb.is_open(url) is False
        cb.release_probe(url)
        assert url not in cb._probe_in_flight
        assert cb.is_open(url) is False  # slot free again for a new probe


# ---------------------------------------------------------------------------
# try_backend_with_fallback: 5xx records circuit failures with retry OFF
# ---------------------------------------------------------------------------

class TestCircuitBreaker5xxRecording:
    @pytest.mark.asyncio
    async def test_5xx_with_retry_off_trips_breaker_and_returns_response(self):
        """Retry disabled: repeated 500s must record failures and trip breaker,
        while the last 5xx response is still returned to the client (not raised)."""
        import httpx
        from llm_gateway.proxy_helpers import try_backend_with_fallback, _circuit_breaker

        url = "http://5xx-noretry:8000"
        # Isolate: clean slate on the singleton for this URL
        _circuit_breaker._circuits.pop(url, None)
        _circuit_breaker._clear_probe(url)
        orig_threshold = _circuit_breaker.FAILURE_THRESHOLD
        _circuit_breaker.FAILURE_THRESHOLD = 2
        try:
            backend = MagicMock()
            backend.base_url = url
            backend.fallback_urls = []
            backend.name = "vllm-5xx"

            def make_500():
                r = MagicMock()
                r.status_code = 500
                r.aclose = AsyncMock()
                return r

            mock_client = AsyncMock()
            mock_client.build_request = MagicMock(return_value=MagicMock())
            mock_client.send = AsyncMock(side_effect=[make_500(), make_500()])
            mock_client.is_closed = False

            with patch("llm_gateway.proxy_helpers._get_client", return_value=mock_client):
                # First request: 5xx returned, one circuit failure recorded
                resp, used_url, _ = await try_backend_with_fallback(
                    backend, "v1/chat/completions", "POST", {}, {"model": "test"}, None,
                    enable_retry=False,
                )
                # Response returned to the client, not raised
                assert resp.status_code == 500
                assert used_url == url
                assert _circuit_breaker._get(url)["failures"] == 1
                assert _circuit_breaker._get(url)["state"] == "closed"
                # Second request trips the breaker at threshold 2
                resp2, used_url2, _ = await try_backend_with_fallback(
                    backend, "v1/chat/completions", "POST", {}, {"model": "test"}, None,
                    enable_retry=False,
                )
            assert resp2.status_code == 500
            c = _circuit_breaker._get(url)
            assert c["failures"] >= 2
            assert c["state"] == "open"
            # The returned response must NOT have been closed
            assert not resp2.aclose.called
            assert mock_client.send.call_count == 2
        finally:
            _circuit_breaker.FAILURE_THRESHOLD = orig_threshold
            _circuit_breaker._circuits.pop(url, None)
            _circuit_breaker._clear_probe(url)

    @pytest.mark.asyncio
    async def test_5xx_with_retry_off_falls_through_to_fallback_url(self):
        """5xx on primary (retry off) tries the fallback URL instead of returning
        the 5xx immediately, and closes the superseded 5xx response."""
        import httpx
        from llm_gateway.proxy_helpers import try_backend_with_fallback, _circuit_breaker

        primary = "http://5xx-primary:8000"
        fallback = "http://5xx-fallback:8000"
        for u in (primary, fallback):
            _circuit_breaker._circuits.pop(u, None)
            _circuit_breaker._clear_probe(u)
        try:
            backend = MagicMock()
            backend.base_url = primary
            backend.fallback_urls = [fallback]
            backend.name = "vllm-fb"

            resp500 = MagicMock()
            resp500.status_code = 503
            resp500.aclose = AsyncMock()
            resp200 = MagicMock()
            resp200.status_code = 200

            mock_client = AsyncMock()
            mock_client.build_request = MagicMock(return_value=MagicMock())
            mock_client.send = AsyncMock(side_effect=[resp500, resp200])
            mock_client.is_closed = False

            with patch("llm_gateway.proxy_helpers._get_client", return_value=mock_client):
                resp, used_url, _ = await try_backend_with_fallback(
                    backend, "v1/chat/completions", "POST", {}, {"model": "test"}, None,
                    enable_retry=False,
                )
            assert resp.status_code == 200
            assert used_url == fallback
            resp500.aclose.assert_awaited_once()  # superseded 5xx released
            # Fallback success closed its circuit; primary recorded a failure
            assert _circuit_breaker._get(fallback)["state"] == "closed"
            assert _circuit_breaker._get(primary)["failures"] == 1
        finally:
            for u in (primary, fallback):
                _circuit_breaker._circuits.pop(u, None)
                _circuit_breaker._clear_probe(u)


# ---------------------------------------------------------------------------
# serialize_json_body: WAF-evasion markup escaping
# ---------------------------------------------------------------------------

class TestSerializeJsonBody:
    def test_lossless_roundtrip(self):
        """\\u003c/\\u003e/\\u0026 escapes are decoded back to the original chars by any JSON parser."""
        import json as _json
        from llm_gateway.proxy_helpers import serialize_json_body

        payload = {
            "messages": [{"role": "user", "content": 'probe <script>alert(1)</script> q=""><svg onload=1> & AT&T'}],
            "model": "qwen",
        }
        raw = serialize_json_body(payload)
        assert _json.loads(raw.decode("utf-8")) == payload

    def test_wire_bytes_contain_no_markup_characters(self):
        """Raw wire bytes must not contain '<', '>' or '&' so signature WAFs can't match XSS patterns."""
        from llm_gateway.proxy_helpers import serialize_json_body

        payload = {"messages": [{"role": "user", "content": "<script>alert(1)</script><img src=x onerror=alert(1)>"}]}
        raw = serialize_json_body(payload)
        assert b"<" not in raw
        assert b">" not in raw
        assert b"&" not in raw
        assert b"\\u003cscript\\u003e" in raw

    def test_non_ascii_still_escaped(self):
        """The pre-existing ensure_ascii behaviour for multibyte UTF-8 is preserved."""
        from llm_gateway.proxy_helpers import serialize_json_body

        raw = serialize_json_body({"t": "café \u2014 \U0001f600"})
        raw.decode("ascii")  # must be pure ASCII
        assert "café".encode("utf-8") not in raw

    def test_unicode_escapes_in_input_not_double_escaped(self):
        r"""Literal backslash-u sequences in content must survive as literal text."""
        import json as _json
        from llm_gateway.proxy_helpers import serialize_json_body

        payload = {"q": "literal \\u003c tag"}
        raw = serialize_json_body(payload)
        assert _json.loads(raw.decode("utf-8")) == payload


# ---------------------------------------------------------------------------
# UpstreamConnectionReset wrapping
# ---------------------------------------------------------------------------

class TestUpstreamConnectionReset:
    @pytest.mark.asyncio
    async def test_terminal_transport_error_is_wrapped(self):
        """Exhausted transport failures surface as UpstreamConnectionReset with an actionable message."""
        import httpx
        from llm_gateway.proxy_helpers import try_backend_with_fallback, UpstreamConnectionReset, _circuit_breaker

        backend = MagicMock()
        backend.base_url = "http://backend-reset-wrap:8000"
        backend.fallback_urls = []
        backend.name = "vllm-reset-wrap"

        mock_client = AsyncMock()
        mock_client.build_request = MagicMock(return_value=MagicMock())
        mock_client.send = AsyncMock(side_effect=httpx.ReadError(""))  # empty message, like the real WAF reset
        mock_client.is_closed = False

        try:
            with patch("llm_gateway.proxy_helpers._get_client", return_value=mock_client):
                with patch("llm_gateway.proxy_helpers._reset_client", new_callable=AsyncMock):
                    with pytest.raises(UpstreamConnectionReset) as ei:
                        await try_backend_with_fallback(
                            backend, "v1/chat/completions", "POST", {}, {"model": "qwen"}, None,
                            enable_retry=False,
                        )
            # Still catchable as the original error types (handler compatibility)
            assert isinstance(ei.value, httpx.ReadError)
            assert isinstance(ei.value, httpx.TransportError)
            assert "connection reset before response headers" in str(ei.value).lower()
            assert "http://backend-reset-wrap:8000" in str(ei.value)
            assert isinstance(ei.value.original, httpx.ReadError)
        finally:
            _circuit_breaker._circuits.pop(backend.base_url, None)
            _circuit_breaker._clear_probe(backend.base_url)

    def test_upstream_connection_reset_is_importable(self):
        from llm_gateway.proxy_helpers import UpstreamConnectionReset  # noqa: F401


class TestGetTargetBackendProviderId:
    """A ``provider/model`` prefix or ``provider`` argument also matches backend.provider_id."""

    @staticmethod
    def _setup():
        from llm_gateway.models import BackendType, LLMBackend
        from llm_gateway.services import ConfigService

        gpu = LLMBackend(name="gpu-box", base_url="http://gpu:8000", backend_type=BackendType.OPENAI,
                         models=["m1"], provider_id="mistral")
        other = LLMBackend(name="other", base_url="http://other:8000", backend_type=BackendType.OPENAI,
                           models=["m1"], provider_id="groq")
        service = MagicMock(spec=ConfigService)
        service.list_backends = AsyncMock(return_value=[other, gpu])

        async def get_setting(_session, key, default=""):
            return default if key != "ENABLE_EXPERIMENTAL_ROUTING" else "false"

        service.get_setting = AsyncMock(side_effect=get_setting)
        return gpu, other, service, AsyncMock()

    @pytest.mark.asyncio
    async def test_model_prefix_matches_provider_id(self):
        from llm_gateway.proxy_helpers import get_target_backend

        gpu, _other, service, session = self._setup()
        # "mistral" is neither a backend name nor a backend_type value.
        assert await get_target_backend("mistral/m1", service, session) is gpu

    @pytest.mark.asyncio
    async def test_provider_argument_matches_provider_id_case_insensitively(self):
        from llm_gateway.proxy_helpers import get_target_backend

        gpu, _other, service, session = self._setup()
        assert await get_target_backend("m1", service, session, provider="MISTRAL") is gpu

    @pytest.mark.asyncio
    async def test_unknown_provider_argument_still_404(self):
        from llm_gateway.proxy_helpers import get_target_backend

        _gpu, _other, service, session = self._setup()
        with pytest.raises(HTTPException) as ei:
            await get_target_backend("m1", service, session, provider="nope")
        assert ei.value.status_code == 404
