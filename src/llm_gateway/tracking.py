import time

_ACTIVE_WINDOW = 300      # seconds — IPs inactive longer than this are dropped
_CLEANUP_INTERVAL = 60    # minimum seconds between cleanup sweeps
_TRAFFIC_WINDOW = 30      # keep last 30 minutes of per-minute request counts

_MAX_TRACKED_IPS = 10_000  # hard ceiling on tracked IPs (evict oldest beyond)
_MAX_USER_AGENT = 200
_MAX_PATH = 120
_MAX_MODELS_PER_IP = 3

# Class-level state so there is exactly one tracking dict regardless of how
# many times the middleware class is instantiated (FastAPI wraps it).
_active_ips: dict[str, "_IpRecord"] = {}
_last_cleanup: float = 0.0

# Rolling traffic counter: deque of (minute_timestamp, count) pairs
_traffic_buckets: dict[int, int] = {}
_traffic_last_prune: float = 0.0

# Case-insensitive substring probes mapped to a canonical client label.
# Order matters only for reporting: the first hit wins, so more specific
# needles (tool SDKs) are listed before generic browser tokens.
_CLIENT_TOOLS = (
    ("python-httpx", "python-httpx"),
    ("python-requests", "python-requests"),
    ("openai/python", "openai-python"),
    ("asyncopenai", "openai-python"),
    ("langchain", "langchain"),
    ("langsmith", "langchain"),
    ("llama-index", "llama-index"),
    ("llamaindex", "llama-index"),
    ("ollama", "ollama"),
    ("vscode", "vscode/cursor"),
    ("continue", "continue"),
    ("postman", "postman"),
    ("go-http", "go-http"),
    ("node-fetch", "node-fetch"),
    ("axios", "axios"),
    ("curl", "curl"),
    ("wget", "wget"),
    ("chrome", "chrome"),
    ("chromium", "chrome"),
    ("firefox", "firefox"),
    ("safari", "safari"),
)


def _client_tool(user_agent: str | None) -> str | None:
    if not user_agent:
        return None
    ua = user_agent.lower()
    for needle, label in _CLIENT_TOOLS:
        if needle in ua:
            return label
    return None


class _IpRecord:
    """Per-IP sightings kept in memory for _ACTIVE_WINDOW seconds."""

    __slots__ = ("last_seen", "count", "user_agent", "real_ip", "client_tool",
                 "last_method", "last_path", "models")

    def __init__(self, last_seen: float):
        self.last_seen = last_seen
        self.count = 0
        self.user_agent: str | None = None
        self.real_ip: str | None = None
        self.client_tool: str | None = None
        self.last_method: str | None = None
        self.last_path: str | None = None
        self.models: list[str] = []

    def touch(self, method: str | None, path: str | None, headers: dict | None):
        self.last_seen = time.time()
        self.count += 1
        if method:
            self.last_method = method[:10]
        if path:
            self.last_path = path[:_MAX_PATH]
        if headers:
            ua = headers.get("user-agent")
            if ua:
                self.user_agent = ua[:_MAX_USER_AGENT]
                self.client_tool = _client_tool(self.user_agent)
            forwarded = headers.get("x-forwarded-for")
            if forwarded and forwarded.split(",")[0].strip():
                self.real_ip = forwarded.split(",")[0].strip()[:64]
            elif headers.get("x-real-ip", "").strip():
                self.real_ip = headers["x-real-ip"].strip()[:64]


def _touch(client_ip: str, method: str | None = None, path: str | None = None,
           headers: dict | None = None) -> "_IpRecord":
    record = _active_ips.get(client_ip)
    if record is None:
        record = _IpRecord(0.0)
        _active_ips[client_ip] = record
    record.touch(method, path, headers)
    return record


def record_model(client_ip: str | None, model: str | None) -> None:
    """Attach a model name to an IP's record (dedup, last 3 kept).

    Safe to call from proxy handlers — never raises, never buffers bodies.
    """
    if not client_ip or not model or model == "unknown":
        return
    try:
        record = _active_ips.get(client_ip)
        if record is None:
            record = _IpRecord(time.time())
            _active_ips[client_ip] = record
        name = model[:80]
        if name in record.models:
            record.models.remove(name)
        record.models.append(name)
        del record.models[:-_MAX_MODELS_PER_IP]
    except Exception:
        pass


def _track_request(client_ip: str, path: str, method: str | None = None,
                   headers: dict | None = None) -> None:
    """Record an IP sighting + per-minute proxy request count.

    Module-level so both the ASGI entrypoint and the legacy dispatch shim
    share one implementation (and the ``global`` statements live in one
    place).
    """
    global _last_cleanup, _traffic_last_prune

    now = time.time()
    _touch(client_ip, method=method, path=path, headers=headers)

    # Count only proxy requests (LLM traffic), not admin/auth/static/health
    is_proxy = not (
        path in ("/", "/health", "/docs", "/openapi.json", "/favicon.ico")
        or path.startswith(("/admin", "/auth", "/static"))
    )
    if is_proxy:
        minute_key = int(now) // 60
        _traffic_buckets[minute_key] = _traffic_buckets.get(minute_key, 0) + 1

    if now - _last_cleanup >= _CLEANUP_INTERVAL:
        cutoff = now - _ACTIVE_WINDOW
        stale = [ip for ip, rec in list(_active_ips.items())
                 if rec.last_seen < cutoff]
        for ip in stale:
            del _active_ips[ip]
        _last_cleanup = now

    if len(_active_ips) > _MAX_TRACKED_IPS:
        by_age = sorted(_active_ips.items(), key=lambda kv: kv[1].last_seen)
        for ip, _ in by_age[:len(_active_ips) - _MAX_TRACKED_IPS]:
            del _active_ips[ip]

    # Prune old traffic buckets every 60s
    if now - _traffic_last_prune >= 60:
        cutoff_minute = int(now) // 60 - _TRAFFIC_WINDOW
        old_keys = [k for k in _traffic_buckets if k < cutoff_minute]
        for k in old_keys:
            del _traffic_buckets[k]
        _traffic_last_prune = now


def _headers_from_scope(scope: dict) -> dict:
    headers = {}
    for raw_key, raw_value in scope.get("headers") or []:
        try:
            key = raw_key.decode("latin-1").lower()
        except Exception:
            continue
        if key in ("user-agent", "x-forwarded-for", "x-real-ip") and key not in headers:
            headers[key] = raw_value.decode("latin-1", "replace")
    return headers


class IPTrackingMiddleware:
    """Pure ASGI accounting middleware — no response inspection at all."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        client_ip = client[0] if client else "unknown"
        _track_request(client_ip, scope["path"], method=scope.get("method"),
                       headers=_headers_from_scope(scope))

        await self.app(scope, receive, send)

    # Kept for backward compatibility with callers/tests that drive it
    # dispatch-style.
    async def dispatch(self, request, call_next):
        client_ip = request.client.host if request.client else "unknown"
        headers = dict(request.headers) if request.headers else None
        _track_request(client_ip, request.url.path,
                       method=request.method, headers=headers)
        return await call_next(request)


def get_active_ips() -> list[dict]:
    """Return all IPs seen within the last 5 minutes, with requester detail.

    Also merges external direct-port callers detected by the GPU agent
    (excluding gateway self/egress traffic) flagged with ``direct: True``.
    """
    now = time.time()
    cutoff = now - _ACTIVE_WINDOW
    result = []
    by_display_ip: dict[str, dict] = {}
    for ip, rec in _active_ips.items():
        if rec.last_seen < cutoff:
            continue
        real_ip = rec.real_ip or None
        entry = {
            "ip": ip,
            "last_seen_seconds_ago": int(now - rec.last_seen),
            "real_ip": real_ip,
            "ip_display": real_ip or ip,
            "user_agent": rec.user_agent,
            "client_tool": rec.client_tool,
            "request_count": rec.count,
            "last_method": rec.last_method,
            "last_path": rec.last_path,
            "models": list(rec.models),
            "direct": False,
        }
        result.append(entry)
        by_display_ip[entry["ip_display"]] = entry
    try:
        from .services.port_access_service import get_direct_caller_ips

        for direct_entry in get_direct_caller_ips(window_seconds=int(_ACTIVE_WINDOW)):
            existing = by_display_ip.get(direct_entry["ip_display"])
            if existing is not None:
                existing["direct"] = True
                for m in direct_entry.get("models") or []:
                    if m not in existing["models"]:
                        existing["models"].append(m)
            else:
                result.append(direct_entry)
                by_display_ip[direct_entry["ip_display"]] = direct_entry
    except Exception:
        pass
    return result


def get_traffic_history(minutes: int = 15) -> list[dict]:
    """Return per-minute request counts for the last N minutes.

    Returns a list of {"minute": <unix seconds>, "label": "HH:MM", "count": N}
    sorted chronologically. Missing minutes are filled with 0.

    `minute` is the start of the bucket as epoch seconds, which is what the
    dashboard plots so it can render the axis in the viewer's own timezone.
    `label` is that minute in **UTC** (not `time.localtime`, which used to
    stamp the clock of whichever container produced the frame: an IST operator
    saw 06:04 at 11:49). Clients that cannot format time zones fall back to it.
    """
    now_minute = int(time.time()) // 60
    result = []
    for offset in range(minutes - 1, -1, -1):
        minute_key = now_minute - offset
        count = _traffic_buckets.get(minute_key, 0)
        ts = minute_key * 60
        t = time.gmtime(ts)
        result.append({"minute": ts, "label": f"{t.tm_hour:02d}:{t.tm_min:02d}", "count": count})
    return result
