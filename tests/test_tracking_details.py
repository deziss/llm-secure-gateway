"""
Tests for the requester-detail enrichment in llm_gateway.tracking
(user agent, X-Forwarded-For real IP, request count, method/path,
client-tool detection, per-IP models) driven through raw ASGI scopes.
"""
import asyncio
import os
import time

import pytest

import llm_gateway.tracking as tracking_mod
from llm_gateway.tracking import IPTrackingMiddleware, _IpRecord


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def make_scope(path="/v1/chat/completions", method="POST", headers=None,
               client=("192.168.48.6", 12345)):
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "headers": raw_headers,
        "client": client,
        "server": ("testserver", 80),
    }


def drive(scope):
    middleware = IPTrackingMiddleware(app=None)

    async def inner_app(scope, receive, send):
        return None

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        return None

    middleware.app = inner_app
    _run(middleware(scope, receive, send))


ENTRY_KEYS = {
    "ip", "last_seen_seconds_ago", "real_ip", "ip_display", "user_agent",
    "client_tool", "request_count", "last_method", "last_path", "models",
    "direct",
}


class TestTrackingDetails:
    def setup_method(self):
        from llm_gateway.services.port_access_service import get_direct_trace_store

        tracking_mod._active_ips.clear()
        tracking_mod._traffic_buckets.clear()
        tracking_mod._last_cleanup = 0.0
        tracking_mod._traffic_last_prune = 0.0
        get_direct_trace_store().clear()

    def test_middleware_records_ua_count_method_path(self):
        drive(make_scope(
            path="/v1/chat/completions", method="POST",
            headers={"user-agent": "curl/8.5.0"},
            client=("10.1.2.3", 5),
        ))
        drive(make_scope(
            path="/v1/completions", method="POST",
            headers={"user-agent": "curl/8.5.0"},
            client=("10.1.2.3", 5),
        ))
        entry = next(e for e in tracking_mod.get_active_ips() if e["ip"] == "10.1.2.3")
        assert set(entry) == ENTRY_KEYS
        assert entry["user_agent"] == "curl/8.5.0"
        assert entry["client_tool"] == "curl"
        assert entry["request_count"] == 2
        assert entry["last_method"] == "POST"
        assert entry["last_path"] == "/v1/completions"
        assert entry["real_ip"] is None
        assert entry["ip_display"] == "10.1.2.3"
        assert entry["models"] == []

    def test_middleware_records_xff_first_hop(self):
        drive(make_scope(
            client=("192.168.48.6", 7),
            headers={
                "x-forwarded-for": "203.0.113.9, 10.0.0.1",
                "x-real-ip": "10.0.0.1",
                "user-agent": "Mozilla/5.0 (X11; Linux) Chrome/125.0",
            },
        ))
        entry = next(e for e in tracking_mod.get_active_ips() if e["ip"] == "192.168.48.6")
        assert entry["real_ip"] == "203.0.113.9"
        assert entry["ip_display"] == "203.0.113.9"
        assert entry["client_tool"] == "chrome"

    def test_middleware_falls_back_to_x_real_ip(self):
        drive(make_scope(client=("172.17.0.2", 7),
                         headers={"x-real-ip": "198.51.100.4"}))
        entry = next(e for e in tracking_mod.get_active_ips() if e["ip"] == "172.17.0.2")
        assert entry["real_ip"] == "198.51.100.4"
        assert entry["ip_display"] == "198.51.100.4"

    def test_user_agent_truncated(self):
        drive(make_scope(client=("10.9.9.9", 1),
                         headers={"user-agent": "x" * 500}))
        entry = next(e for e in tracking_mod.get_active_ips() if e["ip"] == "10.9.9.9")
        assert len(entry["user_agent"]) == 200

    def test_path_truncated(self):
        drive(make_scope(path="/" + "a" * 300, client=("10.9.9.8", 1)))
        entry = next(e for e in tracking_mod.get_active_ips() if e["ip"] == "10.9.9.8")
        assert len(entry["last_path"]) == 120

    def test_record_model_dedup_and_cap(self):
        tracking_mod.record_model("10.0.0.5", "qwen3-30b")
        tracking_mod.record_model("10.0.0.5", "llama-3.1")
        tracking_mod.record_model("10.0.0.5", "qwen3-30b")  # dedup: moves to end
        tracking_mod.record_model("10.0.0.5", "gpt-4o")
        tracking_mod.record_model("10.0.0.5", "mistral")    # evicts oldest
        tracking_mod.record_model("10.0.0.5", None)
        tracking_mod.record_model("10.0.0.5", "unknown")
        entry = next(e for e in tracking_mod.get_active_ips() if e["ip"] == "10.0.0.5")
        assert entry["models"] == ["qwen3-30b", "gpt-4o", "mistral"]

    def test_record_model_then_middleware_merges(self):
        tracking_mod.record_model("10.0.0.6", "qwen3-30b")
        drive(make_scope(client=("10.0.0.6", 3),
                         headers={"user-agent": "python-httpx/0.27"}))
        entry = next(e for e in tracking_mod.get_active_ips() if e["ip"] == "10.0.0.6")
        assert entry["models"] == ["qwen3-30b"]
        assert entry["client_tool"] == "python-httpx"
        assert entry["request_count"] == 1

    def test_record_model_unknown_ip_ignored_for_falsy(self):
        tracking_mod.record_model(None, "qwen3-30b")
        tracking_mod.record_model("10.0.0.7", "")
        assert tracking_mod.get_active_ips() == []

    def test_stale_sweep_prunes_records(self):
        tracking_mod._active_ips["old.ip"] = _IpRecord(0.0)
        tracking_mod._last_cleanup = 0.0  # force sweep
        drive(make_scope(client=("10.0.0.1", 1)))
        ips = {e["ip"] for e in tracking_mod.get_active_ips()}
        assert "old.ip" not in ips
        assert "10.0.0.1" in ips

    def test_cap_evicts_oldest(self):
        now = 1_000_000.0
        for i in range(tracking_mod._MAX_TRACKED_IPS):
            rec = _IpRecord(now)
            tracking_mod._active_ips[f"10.0.{i // 256}.{i % 256}"] = rec
        tracking_mod._active_ips["oldest.ip"] = _IpRecord(now - 1000)
        tracking_mod._last_cleanup = 1e12  # skip stale sweep
        tracking_mod._track_request("10.99.0.1", "/v1/chat/completions")
        assert len(tracking_mod._active_ips) == tracking_mod._MAX_TRACKED_IPS
        assert "oldest.ip" not in tracking_mod._active_ips
        assert "10.99.0.1" in tracking_mod._active_ips


UA_CASES = [
    ("curl/8.5.0", "curl"),
    ("Wget/1.21", "wget"),
    ("python-httpx/0.27.0", "python-httpx"),
    ("python-requests/2.31.0", "python-requests"),
    ("OpenAI/Python 1.35.0", "openai-python"),
    ("AsyncOpenAI/AsyncGroq 0.9", "openai-python"),
    ("LangChain/0.1.13", "langchain"),
    ("langsmith/0.1.77", "langchain"),
    ("LlamaIndex/0.10.40", "llama-index"),
    ("llama-index-python/0.2", "llama-index"),
    ("ollama/0.3.6", "ollama"),
    ("node/20 vscode/1.90", "vscode/cursor"),
    ("Continue/1.0", "continue"),
    ("PostmanRuntime/7.37.3", "postman"),
    ("Go-http-client/2.0", "go-http"),
    ("node-fetch/1.0", "node-fetch"),
    ("axios/1.7.2", "axios"),
    ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36", "chrome"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) Gecko/20100101 Firefox/126.0", "firefox"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/17.4 Safari/605.1.15", "safari"),
    ("", None),
    ("完全未知/9", None),
]


@pytest.mark.parametrize("ua,expected", UA_CASES)
def test_client_tool_detection(ua, expected):
    assert tracking_mod._client_tool(ua or None) == expected


def test_get_active_ips_backward_compatible_keys():
    tracking_mod._active_ips.clear()
    tracking_mod._active_ips["1.2.3.4"] = _IpRecord(__import__("time").time())
    entry = tracking_mod.get_active_ips()[0]
    assert "ip" in entry and "last_seen_seconds_ago" in entry


class TestTrafficHistory:
    """Live-traffic buckets must carry a machine-readable minute and a UTC label.

    Regression: the label used to be time.localtime() of the *server*, so an
    operator in IST looked at a 15-minute chart stamped 5.5 hours in the past.
    """

    def setup_method(self):
        tracking_mod._traffic_buckets.clear()

    def teardown_method(self):
        tracking_mod._traffic_buckets.clear()

    def test_shape_minute_label_count(self):
        now_minute = int(time.time()) // 60
        tracking_mod._traffic_buckets[now_minute] = 7
        history = tracking_mod.get_traffic_history(15)
        assert len(history) == 15
        last = history[-1]
        assert last["count"] == 7
        assert last["minute"] == now_minute * 60
        assert last["minute"] % 60 == 0
        assert last["label"] == time.strftime("%H:%M", time.gmtime(last["minute"]))

    def test_minutes_are_consecutive(self):
        history = tracking_mod.get_traffic_history(4)
        minutes = [h["minute"] for h in history]
        assert minutes == list(range(minutes[-1] - 180, minutes[-1] + 60, 60))

    @pytest.mark.skipif(not hasattr(time, "tzset"), reason="POSIX tz handling")
    def test_label_ignores_the_servers_own_timezone(self):
        """With TZ=Asia/Kolkata the label must stay UTC, as it was not before."""
        previous = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Kolkata"
        time.tzset()
        try:
            now_minute = int(time.time()) // 60
            tracking_mod._traffic_buckets[now_minute] = 1
            entry = tracking_mod.get_traffic_history(15)[-1]
            assert entry["minute"] == now_minute * 60
            assert entry["label"] == time.strftime("%H:%M", time.gmtime(entry["minute"]))
            # IST is +05:30 from UTC, so the old localtime label could never match.
            assert entry["label"] != time.strftime("%H:%M", time.localtime(entry["minute"]))
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()

    def test_missing_minutes_filled_with_zero(self):
        assert [h["count"] for h in tracking_mod.get_traffic_history(3)] == [0, 0, 0]
