"""In-process live statistics per (server, model).

Each key keeps a ring of 60 one-second buckets. Updates are O(1); reads walk at most
60 buckets per key. The clock is injectable so tests can drive time.

Definitions (see ``LiveStats.snapshot``):
  rps_10s / rps_60s        dispatched requests over the window / window length
  waiting                  dispatched, no first byte yet
  generating               first byte received, not finished
  tok_s_decode             mean over requests of output_tokens / (end - first_token), 60 s
  tok_s_throughput         sum of output tokens over 60 s / 60
  ttft_p50_ms              median time-to-first-token over 60 s
  inflight_bytes           bytes of response body currently buffered by in-flight requests
  tokens_estimated         any request in the 60 s window had an estimated token count
"""
from __future__ import annotations

import statistics
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

WINDOW_S = 60
SHORT_WINDOW_S = 10
TTFT_SAMPLES_PER_BUCKET = 64
TTFT_HIST_EDGES_MS: tuple[int, ...] = (10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000)
TTFT_HIST_LEN = len(TTFT_HIST_EDGES_MS) + 1
IDLE_EVICT_S = 120           # a key with nothing in flight and no writes for this long is dropped
MAX_MODELS_PER_SERVER = 200  # model names are client-supplied; overflow shares the "other" key
OVERFLOW_MODEL = "other"
MINUTE_ROLLUP_RETENTION_S = 0      # evict confirmed closed minute buckets immediately
ROLLUP_INFLIGHT_TTL_S = 300        # a flush that neither confirmed nor released in this long is retried

Key = tuple[str, str, str]  # (server, server_type, model)


def _new_ttft_hist() -> list[int]:
    return [0] * TTFT_HIST_LEN


def hist_bucket_index(value_ms: float) -> int:
    for idx, edge in enumerate(TTFT_HIST_EDGES_MS):
        if value_ms <= edge:
            return idx
    return len(TTFT_HIST_EDGES_MS)


def add_hist_sample(hist: list[int], value_ms: float) -> None:
    if len(hist) != TTFT_HIST_LEN:
        hist[:] = (hist + [0] * TTFT_HIST_LEN)[:TTFT_HIST_LEN]
    hist[hist_bucket_index(value_ms)] += 1


def merge_histograms(hists: list[Optional[list[int]]]) -> list[int]:
    out = _new_ttft_hist()
    for h in hists:
        if not h:
            continue
        for i in range(min(len(h), TTFT_HIST_LEN)):
            out[i] += int(h[i] or 0)
    return out


def gauge_average(rows, sum_attr: str, count_attr: str, ndigits: int = 2) -> Optional[float]:
    """Average of a server-reported gauge over telemetry rows.

    Each row contributes ``sum_attr`` over ``count_attr`` samples. A row with no
    count but a non-zero sum is a legacy row written before per-gauge counts
    existed; its sum is divided by ``server_scrape_count`` instead. Returns None
    when no row ever reported the gauge, so an engine without that metric reads
    as "no data" rather than 0.
    """
    total_s = 0.0
    total_n = 0
    for r in rows:
        s = float(getattr(r, sum_attr, 0) or 0)
        c = int(getattr(r, count_attr, 0) or 0)
        if c > 0:
            total_s += s
            total_n += c
        elif s > 0:
            scrapes = int(getattr(r, "server_scrape_count", 0) or 0)
            if scrapes > 0:
                total_s += s
                total_n += scrapes
    return round(total_s / total_n, ndigits) if total_n > 0 else None


def percentile_from_hist(hist: Optional[list[int]], p: float) -> Optional[float]:
    """Compute approximate percentile p in [0, 1] from a fixed TTFT histogram."""
    if not hist:
        return None
    total = sum(int(x or 0) for x in hist[:TTFT_HIST_LEN])
    if total <= 0:
        return None
    target = total * p
    cum = 0
    for i in range(TTFT_HIST_LEN):
        cnt = int(hist[i] or 0) if i < len(hist) else 0
        if cnt <= 0:
            continue
        lo = 0.0 if i == 0 else float(TTFT_HIST_EDGES_MS[i - 1])
        hi = float(TTFT_HIST_EDGES_MS[i]) if i < len(TTFT_HIST_EDGES_MS) else float(TTFT_HIST_EDGES_MS[-1]) * 2.0
        if cum + cnt >= target:
            frac = (target - cum) / cnt
            return round(lo + frac * (hi - lo), 2)
        cum += cnt
    return float(TTFT_HIST_EDGES_MS[-1])


def calculate_percentile(values: list[float], p: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * p
    f = int(k)
    c = min(f + 1, len(s) - 1)
    d = k - f
    return s[f] + (s[c] - s[f]) * d


@dataclass
class _Bucket:
    sec: int = -1
    requests: int = 0
    errors: int = 0
    out_tokens: int = 0
    deltas: int = 0
    decode_tps_sum: float = 0.0
    decode_n: int = 0
    itl_sum_ms: float = 0.0
    itl_n: int = 0
    ttft: list[float] = field(default_factory=list)
    estimated: bool = False

    def reset(self, sec: int) -> None:
        self.sec = sec
        self.requests = 0
        self.errors = 0
        self.out_tokens = 0
        self.deltas = 0
        self.decode_tps_sum = 0.0
        self.decode_n = 0
        self.itl_sum_ms = 0.0
        self.itl_n = 0
        self.ttft = []
        self.estimated = False


@dataclass
class _MinuteBucket:
    bucket_time: datetime
    server: str
    server_type: str
    model: str
    requests: int = 0
    errors: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    delta_events: int = 0
    ttft_sum_ms: float = 0.0
    ttft_count: int = 0
    ttft_hist: list[int] = field(default_factory=_new_ttft_hist)
    decode_tps_sum: float = 0.0
    decode_n: int = 0
    itl_sum_ms: float = 0.0
    itl_count: int = 0
    duration_sum_ms: float = 0.0
    waiting_sum: int = 0
    generating_sum: int = 0
    samples_count: int = 0
    server_rps_sum: float = 0.0
    server_tok_s_sum: float = 0.0
    server_running_sum: int = 0
    server_waiting_sum: int = 0
    kv_cache_pct_sum: float = 0.0
    server_scrape_count: int = 0
    # Per-gauge sample counts: a gauge the engine never reports (e.g. no KV-cache
    # series on the vLLM production-stack router) must average to "no data", not 0.
    server_running_count: int = 0
    server_waiting_count: int = 0
    kv_cache_count: int = 0
    # Efficiency ratios carry their own sample counts: engines without prefix
    # counters (or spec decoding on) must not dilute the average.
    prefix_hit_pct_sum: float = 0.0
    prefix_hit_count: int = 0
    spec_accept_pct_sum: float = 0.0
    spec_accept_count: int = 0


@dataclass
class _KeyState:
    server_type: str
    buckets: list[_Bucket] = field(default_factory=lambda: [_Bucket() for _ in range(WINDOW_S)])
    waiting: int = 0
    generating: int = 0
    inflight_bytes: int = 0
    last_active: float = 0.0


GAUGE_STALE_S = 30  # a scrape older than this no longer fills per-second gauge points


class LiveStats:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.Lock()
        self._keys: dict[Key, _KeyState] = {}
        self._minute_buckets: dict[tuple[datetime, str, str], _MinuteBucket] = {}
        # Counters already confirmed in model_telemetry_rollups, per bucket key,
        # and keys whose flush is in-flight (not yet confirmed/released).
        self._rollup_stored: dict[tuple[datetime, str, str], dict] = {}
        self._rollup_inflight: dict[tuple[datetime, str, str], float] = {}
        # Latest server-scrape gauges per (server, model) for the per-second view:
        # (monotonic second, running, waiting, kv_cache_pct), newest last.
        self._gauge_samples: dict[tuple[str, str], list[tuple[int, Optional[int], Optional[int], Optional[float]]]] = {}

    # ------------------------------------------------------------------ helpers
    def now(self) -> float:
        return self._clock()

    def _bucket_time(self, now: Optional[float | datetime] = None) -> datetime:
        if isinstance(now, datetime):
            if now.tzinfo is not None:
                now = now.astimezone(timezone.utc).replace(tzinfo=None)
            return now.replace(second=0, microsecond=0)
        if self._wall_clock is not None:
            dt = self._wall_clock()
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt.replace(second=0, microsecond=0)
        if now is not None and now > 1_000_000_000:
            return datetime.fromtimestamp(now, tz=timezone.utc).replace(tzinfo=None, second=0, microsecond=0)
        return datetime.now(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)

    def _get_or_create_minute_bucket(self, b_time: datetime, server: str, server_type: str, model: str) -> _MinuteBucket:
        key = (b_time, server, model)
        b = self._minute_buckets.get(key)
        if b is None:
            b = _MinuteBucket(bucket_time=b_time, server=server, server_type=server_type, model=model)
            self._minute_buckets[key] = b
        return b

    def resolve(self, key: Key) -> Key:
        """The key a request is accounted under: ``key``, or the server's "other" bucket
        once that server already tracks MAX_MODELS_PER_SERVER distinct models."""
        with self._lock:
            return self._resolve(key)

    def _resolve(self, key: Key) -> Key:
        if key in self._keys:
            return key
        if sum(1 for k in self._keys if k[0] == key[0]) >= MAX_MODELS_PER_SERVER:
            return (key[0], key[1], OVERFLOW_MODEL)
        return key

    def _evict_idle(self, now: float) -> None:
        for k, st in list(self._keys.items()):
            if (now - st.last_active > IDLE_EVICT_S
                    and not (st.waiting or st.generating or st.inflight_bytes)):
                del self._keys[k]

    def _state(self, key: Key) -> _KeyState:
        st = self._keys.get(key)
        now = self.now()
        if st is None:
            self._evict_idle(now)
            key = self._resolve(key)
            st = self._keys.get(key)
            if st is None:
                st = _KeyState(server_type=key[1])
                self._keys[key] = st
        st.last_active = now
        return st

    @staticmethod
    def _bucket(st: _KeyState, now: float) -> _Bucket:
        sec = int(now)
        b = st.buckets[sec % WINDOW_S]
        if b.sec != sec:
            b.reset(sec)
        return b

    @staticmethod
    def _window(st: _KeyState, now: float, span: int):
        """Buckets whose second falls inside the last ``span`` seconds."""
        cur = int(now)
        cutoff = cur - span  # exclusive
        for b in st.buckets:
            if b.sec > cutoff and b.sec <= cur:
                yield b

    # ------------------------------------------------------------------ writes
    def dispatch(self, key: Key, now: Optional[float | datetime] = None) -> None:
        raw_now = self.now() if now is None or isinstance(now, datetime) else now
        with self._lock:
            st = self._state(key)
            st.waiting += 1
            self._bucket(st, raw_now).requests += 1

            b_time = self._bucket_time(now)
            mb = self._get_or_create_minute_bucket(b_time, key[0], key[1], key[2])
            mb.requests += 1

    def retarget(self, old: Key, new: Key, now: Optional[float | datetime] = None) -> None:
        """Move a still-waiting request from one key to another (post-fallback)."""
        if old == new:
            return
        raw_now = self.now() if now is None or isinstance(now, datetime) else now
        with self._lock:
            so = self._state(old)
            so.waiting = max(0, so.waiting - 1)
            bo = self._bucket(so, raw_now)
            bo.requests = max(0, bo.requests - 1)
            sn = self._state(new)
            sn.waiting += 1
            self._bucket(sn, raw_now).requests += 1

            b_time = self._bucket_time(now)
            mb_old = self._get_or_create_minute_bucket(b_time, old[0], old[1], old[2])
            mb_old.requests = max(0, mb_old.requests - 1)
            mb_new = self._get_or_create_minute_bucket(b_time, new[0], new[1], new[2])
            mb_new.requests += 1

    def first_token(self, key: Key, now: Optional[float] = None, ttft: Optional[float] = None) -> None:
        raw_now = self.now() if now is None else now
        with self._lock:
            st = self._state(key)
            if st.waiting > 0:
                st.waiting -= 1
            st.generating += 1
            # The per-second view shows TTFT in the second the first token arrived,
            # not when the (possibly minute-long) request finishes.
            if ttft is not None and ttft >= 0:
                b = self._bucket(st, raw_now)
                if len(b.ttft) < TTFT_SAMPLES_PER_BUCKET:
                    b.ttft.append(ttft)

    def progress(self, key: Key, tokens: int, deltas: int = 0, now: Optional[float] = None) -> None:
        """Partial output tokens (and SSE delta events) for a still-running request.

        Without this, ``tok_s_throughput(_live)`` stays at 0 for the whole duration of a
        stream and only jumps when the request finishes. Minute rollups are untouched:
        ``finish`` credits them with the request's full token count exactly once.
        """
        if tokens <= 0 and deltas <= 0:
            return
        raw_now = self.now() if now is None or isinstance(now, datetime) else now
        with self._lock:
            st = self._state(key)
            b = self._bucket(st, raw_now)
            if tokens > 0:
                b.out_tokens += tokens
            if deltas > 0:
                b.deltas += deltas

    def finish(
        self,
        key: Key,
        *,
        was_generating: bool,
        success: bool,
        cancelled: bool = False,
        output_tokens: int = 0,
        prompt_tokens: int = 0,
        total_tokens: int = 0,
        decode_seconds: Optional[float] = None,
        duration_s: Optional[float] = None,
        ttft: Optional[float] = None,
        itl_ms: Optional[float] = None,
        estimated: bool = False,
        already_counted: int = 0,
        delta_events: int = 0,
        already_counted_deltas: int = 0,
        ttft_recorded_live: bool = False,
        now: Optional[float | datetime] = None,
    ) -> None:
        raw_now = self.now() if now is None or isinstance(now, datetime) else now
        with self._lock:
            st = self._state(key)
            if was_generating:
                st.generating = max(0, st.generating - 1)
            else:
                st.waiting = max(0, st.waiting - 1)
            b = self._bucket(st, raw_now)
            if not success and not cancelled:
                b.errors += 1
            # ``already_counted``: tokens credited live via progress() while the request
            # was streaming. Only the remainder lands in the second bucket; minute
            # rollups below always take the request's full figures exactly once.
            if output_tokens > 0:
                b.out_tokens += max(0, output_tokens - already_counted)
                if decode_seconds and decode_seconds > 0:
                    b.decode_tps_sum += output_tokens / decode_seconds
                    b.decode_n += 1
            if delta_events > 0:
                b.deltas += max(0, delta_events - already_counted_deltas)
            # Second-bucket ITL mirrors the minute rollup below, so the live
            # columns can show gateway-measured inter-token latency too.
            if itl_ms is not None and itl_ms >= 0:
                b.itl_sum_ms += itl_ms
                b.itl_n += 1
            elif decode_seconds and decode_seconds > 0 and output_tokens - already_counted > 1 and output_tokens > 1:
                b.itl_sum_ms += (decode_seconds / (output_tokens - 1)) * 1000.0
                b.itl_n += 1
            if (ttft is not None and ttft >= 0 and not ttft_recorded_live
                    and len(b.ttft) < TTFT_SAMPLES_PER_BUCKET):
                b.ttft.append(ttft)
            if estimated:
                b.estimated = True

            # Minute bucket aggregation
            b_time = self._bucket_time(now)
            mb = self._get_or_create_minute_bucket(b_time, key[0], key[1], key[2])
            if not success and not cancelled:
                mb.errors += 1
            mb.completion_tokens += output_tokens
            mb.prompt_tokens += prompt_tokens
            mb.total_tokens += (total_tokens if total_tokens else (prompt_tokens + output_tokens))
            mb.delta_events += delta_events

            if decode_seconds and decode_seconds > 0 and output_tokens > 0:
                mb.decode_tps_sum += output_tokens / decode_seconds
                mb.decode_n += 1

            if ttft is not None and ttft >= 0:
                ttft_ms = ttft * 1000.0
                mb.ttft_sum_ms += ttft_ms
                mb.ttft_count += 1
                add_hist_sample(mb.ttft_hist, ttft_ms)

            if itl_ms is not None and itl_ms >= 0:
                mb.itl_sum_ms += itl_ms
                mb.itl_count += 1
            elif decode_seconds and decode_seconds > 0 and output_tokens > 1:
                calc_itl = (decode_seconds / (output_tokens - 1)) * 1000.0
                mb.itl_sum_ms += calc_itl
                mb.itl_count += 1

            if duration_s is not None and duration_s >= 0:
                mb.duration_sum_ms += duration_s * 1000.0
            elif ttft is not None or decode_seconds is not None:
                dur = (ttft or 0.0) + (decode_seconds or 0.0)
                if dur > 0:
                    mb.duration_sum_ms += dur * 1000.0

    def add_inflight_bytes(self, key: Key, delta: int) -> None:
        with self._lock:
            st = self._state(key)
            st.inflight_bytes = max(0, st.inflight_bytes + delta)

    def sample_concurrency(self, now: Optional[float | datetime] = None) -> None:
        with self._lock:
            b_time = self._bucket_time(now)
            for (srv, stype, mdl), st in self._keys.items():
                mb = self._get_or_create_minute_bucket(b_time, srv, stype, mdl)
                mb.waiting_sum += st.waiting
                mb.generating_sum += st.generating
                mb.samples_count += 1

    def record_server_scrape(
        self,
        server: str,
        server_type: str,
        model: str,
        *,
        server_rps: Optional[float] = None,
        server_tok_s: Optional[float] = None,
        server_running: Optional[int] = None,
        server_waiting: Optional[int] = None,
        kv_cache_pct: Optional[float] = None,
        prefix_hit_pct: Optional[float] = None,
        spec_accept_pct: Optional[float] = None,
        now: Optional[float | datetime] = None,
    ) -> None:
        with self._lock:
            if server_running is not None or server_waiting is not None or kv_cache_pct is not None:
                sec = int(self.now())
                ring = self._gauge_samples.setdefault((server, model), [])
                ring.append((sec, server_running, server_waiting, kv_cache_pct))
                while ring and ring[0][0] < sec - WINDOW_S - GAUGE_STALE_S:
                    ring.pop(0)
            b_time = self._bucket_time(now)
            mb = self._get_or_create_minute_bucket(b_time, server, server_type, model)
            if server_rps is not None:
                mb.server_rps_sum += server_rps
            if server_tok_s is not None:
                mb.server_tok_s_sum += server_tok_s
            if server_running is not None:
                mb.server_running_sum += server_running
                mb.server_running_count += 1
            if server_waiting is not None:
                mb.server_waiting_sum += server_waiting
                mb.server_waiting_count += 1
            if kv_cache_pct is not None:
                mb.kv_cache_pct_sum += kv_cache_pct
                mb.kv_cache_count += 1
            if prefix_hit_pct is not None:
                mb.prefix_hit_pct_sum += prefix_hit_pct
                mb.prefix_hit_count += 1
            if spec_accept_pct is not None:
                mb.spec_accept_pct_sum += spec_accept_pct
                mb.spec_accept_count += 1
            mb.server_scrape_count += 1

    # ------------------------------------------------------------------- reads
    def _format_minute_rollups(self, buckets: list[_MinuteBucket]) -> list[dict]:
        out = []
        for b in buckets:
            p50 = percentile_from_hist(b.ttft_hist, 0.5)
            p90 = percentile_from_hist(b.ttft_hist, 0.9)
            out.append({
                "bucket_time": b.bucket_time,
                "server": b.server,
                "server_type": b.server_type,
                "model": b.model,
                "requests": b.requests,
                "errors": b.errors,
                "prompt_tokens": b.prompt_tokens,
                "completion_tokens": b.completion_tokens,
                "total_tokens": b.total_tokens,
                "delta_events": b.delta_events,
                "ttft_sum_ms": b.ttft_sum_ms,
                "ttft_count": b.ttft_count,
                "ttft_hist": list(b.ttft_hist),
                "ttft_p50_ms": p50,
                "ttft_p90_ms": p90,
                "decode_tps_sum": b.decode_tps_sum,
                "decode_n": b.decode_n,
                "itl_sum_ms": b.itl_sum_ms,
                "itl_count": b.itl_count,
                "duration_sum_ms": b.duration_sum_ms,
                "waiting_sum": b.waiting_sum,
                "generating_sum": b.generating_sum,
                "samples_count": b.samples_count,
                "server_rps_sum": b.server_rps_sum,
                "server_tok_s_sum": b.server_tok_s_sum,
                "server_running_sum": b.server_running_sum,
                "server_waiting_sum": b.server_waiting_sum,
                "kv_cache_pct_sum": b.kv_cache_pct_sum,
                "server_scrape_count": b.server_scrape_count,
                "server_running_count": b.server_running_count,
                "server_waiting_count": b.server_waiting_count,
                "kv_cache_count": b.kv_cache_count,
                "prefix_hit_pct_sum": b.prefix_hit_pct_sum,
                "prefix_hit_count": b.prefix_hit_count,
                "spec_accept_pct_sum": b.spec_accept_pct_sum,
                "spec_accept_count": b.spec_accept_count,
            })
        return out

    # -------------------------------------------------------- rollup durability
    #
    # Persistence is at-least-once: a flush snapshot ("take") stays in memory
    # and re-counts toward later flushes until the DB commit is confirmed
    # ("confirm"). Before this, drain() cleared the buckets *before* the write,
    # so every failed write (aborted txn, unmigrated schema, DB down, container
    # killed mid-flush) silently destroyed that minute's telemetry forever.
    _ROLLUP_COUNT_FIELDS = (
        "requests", "errors", "prompt_tokens", "completion_tokens",
        "total_tokens", "delta_events", "ttft_count", "decode_n", "itl_count",
        "samples_count", "server_scrape_count", "prefix_hit_count",
        "spec_accept_count", "waiting_sum", "generating_sum",
        "server_running_sum", "server_waiting_sum",
        "server_running_count", "server_waiting_count", "kv_cache_count",
    )
    _ROLLUP_SUM_FIELDS = (
        "ttft_sum_ms", "decode_tps_sum", "itl_sum_ms", "duration_sum_ms",
        "server_rps_sum", "server_tok_s_sum", "kv_cache_pct_sum",
        "prefix_hit_pct_sum", "spec_accept_pct_sum",
    )

    def take_minute_rollups(self) -> list[dict]:
        """Snapshot counters not yet confirmed in the DB and mark them in-flight.

        Only pending deltas (accumulated minus already-confirmed) are
        returned; keys currently in-flight by another flush are skipped so
        concurrent flushes never double-send the same counters. A snapshot
        MUST be followed by confirm_minute_rollups() on commit success or
        release_minute_rollups() on failure.
        """
        now = time.time()
        with self._lock:
            self._rollup_inflight = {
                k: t for k, t in self._rollup_inflight.items() if now - t < ROLLUP_INFLIGHT_TTL_S
            }
            out = []
            for key, b in self._minute_buckets.items():
                if key in self._rollup_inflight:
                    continue
                pending = self._pending_locked(b)
                if pending is None:
                    continue
                self._rollup_inflight[key] = now
                out.append(pending)
            return out

    def confirm_minute_rollups(self, rollups: list[dict]) -> None:
        """Confirm a taken snapshot is committed: credit it to stored counters."""
        with self._lock:
            for r in rollups:
                key = (r["bucket_time"], r["server"], r["model"])
                self._rollup_inflight.pop(key, None)
                stored = self._rollup_stored.setdefault(key, {})
                for f in self._ROLLUP_COUNT_FIELDS:
                    stored[f] = stored.get(f, 0) + r[f]
                for f in self._ROLLUP_SUM_FIELDS:
                    stored[f] = stored.get(f, 0.0) + r[f]
                r_hist = r.get("ttft_hist") or []
                if r_hist:
                    s_hist = stored.setdefault("ttft_hist", _new_ttft_hist())
                    for i in range(min(len(r_hist), TTFT_HIST_LEN)):
                        s_hist[i] += int(r_hist[i] or 0)
            self._evict_minute_rollups_locked()

    def release_minute_rollups(self, rollups: list[dict]) -> None:
        """Release a snapshot whose DB write failed; its counters stay pending."""
        with self._lock:
            for r in rollups:
                self._rollup_inflight.pop((r["bucket_time"], r["server"], r["model"]), None)

    def drain_minute_rollups(self) -> list[dict]:
        """DEPRECATED: non-destructive snapshot of pending counters.

        Formerly cleared the in-memory buckets, destroying data whenever the
        following DB write failed. Use take/confirm/release for flushes and
        clear_minute_rollups() in tests that need the old reset semantics.
        """
        with self._lock:
            out = []
            for b in self._minute_buckets.values():
                pending = self._pending_locked(b)
                if pending is not None:
                    out.append(pending)
            return out

    def clear_minute_rollups(self) -> None:
        """Drop every in-memory minute bucket (test isolation helper)."""
        with self._lock:
            self._minute_buckets.clear()
            self._rollup_stored.clear()
            self._rollup_inflight.clear()

    def get_minute_rollups(self) -> list[dict]:
        """Whole-minute snapshots (all accumulated counters), non-destructive."""
        with self._lock:
            buckets = list(self._minute_buckets.values())
        return self._format_minute_rollups(buckets)

    def _pending_locked(self, b: _MinuteBucket) -> Optional[dict]:
        """Formatted bucket minus already-confirmed counters, or None if empty."""
        full = self._format_minute_rollups([b])[0]
        stored = self._rollup_stored.get((b.bucket_time, b.server, b.model))
        if not stored:
            pending = full
        else:
            pending = dict(full)
            for f in self._ROLLUP_COUNT_FIELDS:
                pending[f] = max(0, full[f] - int(stored.get(f, 0)))
            for f in self._ROLLUP_SUM_FIELDS:
                pending[f] = max(0.0, full[f] - stored.get(f, 0.0))
            stored_hist = stored.get("ttft_hist") or []
            full_hist = full.get("ttft_hist") or _new_ttft_hist()
            pending_hist = [
                max(0, int(full_hist[i]) - (int(stored_hist[i]) if i < len(stored_hist) else 0))
                for i in range(TTFT_HIST_LEN)
            ]
            pending["ttft_hist"] = pending_hist
            pending["ttft_p50_ms"] = percentile_from_hist(pending_hist, 0.5)
            pending["ttft_p90_ms"] = percentile_from_hist(pending_hist, 0.9)
            if not pending["requests"] and not pending["errors"] and not pending["total_tokens"] \
                    and not pending["ttft_count"] and not pending["samples_count"] \
                    and not pending["server_scrape_count"] and not pending["itl_count"]:
                return None
        return pending

    def snapshot_open_minutes(
        self,
        server: Optional[str] = None,
        model: Optional[str] = None,
        since: Optional[datetime] = None,
    ) -> list[dict]:
        """Un-committed pending minute rollups in memory (used by read-time planner)."""
        with self._lock:
            out = []
            for b in self._minute_buckets.values():
                if server is not None and b.server != server:
                    continue
                if model is not None and b.model != model:
                    continue
                if since is not None and b.bucket_time < since:
                    continue
                pending = self._pending_locked(b)
                if pending is not None:
                    out.append(pending)
            return out

    def _evict_minute_rollups_locked(self) -> None:
        """Bound memory: drop confirmed closed minute buckets immediately (or after retention)."""
        cur_min = self._bucket_time()
        cutoff = cur_min - timedelta(seconds=max(0, MINUTE_ROLLUP_RETENTION_S))
        stale = []
        for key, b in self._minute_buckets.items():
            if key in self._rollup_inflight:
                continue
            # Keep the open current minute so _rollup_stored prevents double counting on next flush
            if key[0] >= cur_min or key[0] >= cutoff:
                continue
            if self._pending_locked(b) is None:
                stale.append(key)
        for key in stale:
            del self._minute_buckets[key]
            self._rollup_stored.pop(key, None)

    def _sec_to_timestamp(self, now: float, cur_sec: int):
        """Wall-clock formatter for per-second buckets in ``get_1s_history``.

        ``now`` is either epoch seconds or the monotonic clock used by the
        process-wide store. Monotonic values must be anchored to the real clock,
        otherwise the series is stamped with 1970 and cannot be joined with the
        idle-model series the history endpoint synthesises.
        """
        # Whole wall-clock seconds: the stamp of a bucket must not drift between polls
        # (the chart would jitter) and must match the other replicas' stamps (merge).
        offset = 0.0 if now > 1_000_000_000 else time.time() - now

        def fmt(s: int) -> str:
            return datetime.fromtimestamp(int(s + offset), tz=timezone.utc).replace(tzinfo=None).isoformat()

        return fmt

    def get_1s_history(
        self,
        server: Optional[str] = None,
        model: Optional[str] = None,
        now: Optional[float] = None,
    ) -> list[dict]:
        now = self.now() if now is None else now
        cur_sec = int(now)
        sec_ts = self._sec_to_timestamp(now, cur_sec)
        out: list[dict] = []
        with self._lock:
            for (k_server, k_server_type, k_model), st in sorted(self._keys.items()):
                if server is not None and k_server != server:
                    continue
                if model is not None and k_model != model:
                    continue

                long_ = list(self._window(st, now, WINDOW_S))
                short_ = list(self._window(st, now, SHORT_WINDOW_S))
                requests_60 = sum(b.requests for b in long_)
                errors_60 = sum(b.errors for b in long_)
                out_tok = sum(b.out_tokens for b in long_)
                dec_sum = sum(b.decode_tps_sum for b in long_)
                dec_n = sum(b.decode_n for b in long_)
                itl_sum = sum(b.itl_sum_ms for b in long_)
                itl_n = sum(b.itl_n for b in long_)
                out_tok_short = sum(b.out_tokens for b in short_)
                dec_sum_short = sum(b.decode_tps_sum for b in short_)
                dec_n_short = sum(b.decode_n for b in short_)
                deltas_60 = sum(b.deltas for b in long_)
                deltas_short = sum(b.deltas for b in short_)
                ttfts = [t for b in long_ for t in b.ttft]

                ring = self._gauge_samples.get((k_server, k_model), [])
                gi = 0
                last_g = None
                points = []
                for s in range(cur_sec - (WINDOW_S - 1), cur_sec + 1):
                    # Forward-fill the latest scrape at or before this second (scrapes
                    # come every few seconds); stale after GAUGE_STALE_S.
                    while gi < len(ring) and ring[gi][0] <= s:
                        last_g = ring[gi]
                        gi += 1
                    g = last_g if last_g is not None and s - last_g[0] <= GAUGE_STALE_S else None
                    b = st.buckets[s % WINDOW_S]
                    if b.sec == s:
                        p_req = b.requests
                        p_err = b.errors
                        p_tok = b.out_tokens
                        p_del = b.deltas
                        # Generated tokens in this second (streamed progress included).
                        p_tps = float(b.out_tokens)
                        p_p50 = round(statistics.median(b.ttft) * 1000, 1) if b.ttft else None
                        p_p90 = round(calculate_percentile([t * 1000 for t in b.ttft], 0.9), 1) if b.ttft else None
                        p_avg = round(statistics.fmean(b.ttft) * 1000, 1) if b.ttft else None
                        p_itl = round(b.itl_sum_ms / b.itl_n, 1) if b.itl_n else None
                    else:
                        p_req = 0
                        p_err = 0
                        p_tok = 0
                        p_del = 0
                        p_tps = 0.0
                        p_p50 = None
                        p_p90 = None
                        p_avg = None
                        p_itl = None

                    points.append({
                        "sec_offset": s - cur_sec,
                        "timestamp": sec_ts(s),
                        "requests": p_req,
                        "errors": p_err,
                        "tokens": p_tok,
                        "deltas": p_del,
                        "rps": float(p_req),
                        "tok_s": p_tps,
                        "delta_s": float(p_del),
                        "ttft_p50_ms": p_p50,
                        "ttft_p90_ms": p_p90,
                        "ttft_avg_ms": p_avg,
                        "itl_ms": p_itl,
                        "server_running": g[1] if g else None,
                        "server_waiting": g[2] if g else None,
                        "kv_cache_pct": g[3] if g else None,
                    })

                peak_rps = max((p["requests"] for p in points), default=0)
                summary = {
                    "avg_rps": round(requests_60 / WINDOW_S, 3),
                    "peak_rps": float(peak_rps),
                    "total_requests": requests_60,
                    "errors": errors_60,
                    "error_rate_pct": round((errors_60 / requests_60) * 100, 2) if requests_60 else 0.0,
                    "tok_s_decode": round(dec_sum / dec_n, 2) if dec_n else None,
                    "tok_s_throughput": round(out_tok / WINDOW_S, 2),
                    "tok_s_throughput_live": round(out_tok_short / SHORT_WINDOW_S, 2),
                    "tok_s_decode_live": round(dec_sum_short / dec_n_short, 2) if dec_n_short else None,
                    "delta_s_avg": round(deltas_60 / WINDOW_S, 2),
                    "delta_s_live": round(deltas_short / SHORT_WINDOW_S, 2),
                    "total_deltas": deltas_60,
                    "total_tokens": out_tok,
                    "ttft_p50_ms": round(statistics.median(ttfts) * 1000, 1) if ttfts else None,
                    "ttft_p90_ms": round(calculate_percentile([t * 1000 for t in ttfts], 0.9), 1) if ttfts else None,
                    "itl_ms": round(itl_sum / itl_n, 1) if itl_n else None,
                    "server_rps": None,
                    "server_tok_s": None,
                    "server_running_avg": None,
                    "server_waiting_avg": None,
                    "kv_cache_pct_avg": None,
                }
                out.append({
                    "server": k_server,
                    "server_type": k_server_type,
                    "model": k_model,
                    "summary": summary,
                    "series": points,
                    **summary,
                })
        return out

    def snapshot(self, now: Optional[float] = None) -> list[dict]:
        now = self.now() if now is None else now
        out: list[dict] = []
        with self._lock:
            self._evict_idle(now)
            for (server, server_type, model), st in sorted(self._keys.items()):
                short = list(self._window(st, now, SHORT_WINDOW_S))
                long_ = list(self._window(st, now, WINDOW_S))
                requests_60 = sum(b.requests for b in long_)
                errors_60 = sum(b.errors for b in long_)
                out_tok = sum(b.out_tokens for b in long_)
                dec_sum = sum(b.decode_tps_sum for b in long_)
                dec_n = sum(b.decode_n for b in long_)
                itl_sum = sum(b.itl_sum_ms for b in long_)
                itl_n = sum(b.itl_n for b in long_)
                ttfts = [t for b in long_ for t in b.ttft]
                requests_10 = sum(b.requests for b in short)
                out_tok_short = sum(b.out_tokens for b in short)
                dec_sum_short = sum(b.decode_tps_sum for b in short)
                dec_n_short = sum(b.decode_n for b in short)
                deltas_60 = sum(b.deltas for b in long_)
                deltas_short = sum(b.deltas for b in short)
                estimated = any(b.estimated for b in long_)
                active = requests_60 or st.waiting or st.generating or st.inflight_bytes
                if not active:
                    continue
                # Compact per-second RPS sparkline: 60 ints, oldest first, newest last.
                cur_sec = int(now)
                trend = [
                    (st.buckets[s % WINDOW_S].requests
                     if st.buckets[s % WINDOW_S].sec == s else 0)
                    for s in range(cur_sec - (WINDOW_S - 1), cur_sec + 1)
                ]
                out.append({
                    "server": server,
                    "server_type": server_type,
                    "model": model,
                    "rps_10s": round(requests_10 / SHORT_WINDOW_S, 3),
                    "rps_60s": round(requests_60 / WINDOW_S, 3),
                    "requests_60s": requests_60,
                    "errors_60s": errors_60,
                    "waiting": st.waiting,
                    "generating": st.generating,
                    "tok_s_decode": round(dec_sum / dec_n, 2) if dec_n else None,
                    "tok_s_throughput": round(out_tok / WINDOW_S, 2),
                    # Short-window (10 s) values approximate the *current* instantaneous
                    # throughput much faster than the smoothed 60 s averages above.
                    "tok_s_throughput_live": round(out_tok_short / SHORT_WINDOW_S, 2),
                    "tok_s_decode_live": round(dec_sum_short / dec_n_short, 2) if dec_n_short else None,
                    # SSE delta (chunk) events per second: how often the backend actually
                    # pushes a token-chunk, averaged over 60 s and over the live 10 s window.
                    "delta_s_avg": round(deltas_60 / WINDOW_S, 2),
                    "delta_s_live": round(deltas_short / SHORT_WINDOW_S, 2),
                    "total_deltas": deltas_60,
                    "ttft_p50_ms": round(statistics.median(ttfts) * 1000, 1) if ttfts else None,
                    # Gateway-measured inter-token latency (60 s mean). Engines like
                    # the production-stack router report no ITL, so this is often
                    # the only source for the column.
                    "itl_ms": round(itl_sum / itl_n, 1) if itl_n else None,
                    "inflight_bytes": st.inflight_bytes,
                    "tokens_estimated": estimated,
                    "rps_trend": trend,
                })
        return out


_LIVE: LiveStats | None = None
_LIVE_LOCK = threading.Lock()


def get_live_stats() -> LiveStats:
    """Process-wide store used by the proxy hooks and the exporters."""
    global _LIVE
    if _LIVE is None:
        with _LIVE_LOCK:
            if _LIVE is None:
                _LIVE = LiveStats()
    return _LIVE


# --------------------------------------------------------------------------- #
# Hardware (GPU & Node) 1-minute rollup aggregator
# --------------------------------------------------------------------------- #
def _opt_min(cur: Optional[float], val: Optional[float]) -> Optional[float]:
    if val is None:
        return cur
    return val if cur is None else min(cur, val)


def _opt_max(cur: Optional[float], val: Optional[float]) -> Optional[float]:
    if val is None:
        return cur
    return val if cur is None else max(cur, val)


def _opt_max_int(cur: Optional[int], val: Optional[int]) -> Optional[int]:
    if val is None:
        return cur
    return val if cur is None else max(cur, val)


def _to_float(v) -> Optional[float]:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def _to_int(v) -> Optional[int]:
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


@dataclass
class _GpuMinuteBucket:
    bucket_time: datetime
    host: str
    gpu_index: int
    uuid: Optional[str] = None
    util_sum: float = 0.0
    util_cnt: int = 0
    util_min: Optional[float] = None
    util_max: Optional[float] = None
    mem_pct_sum: float = 0.0
    mem_pct_cnt: int = 0
    mem_pct_min: Optional[float] = None
    mem_pct_max: Optional[float] = None
    mem_used_mib_sum: float = 0.0
    mem_used_mib_cnt: int = 0
    mem_total_mib: Optional[float] = None
    temp_sum: float = 0.0
    temp_cnt: int = 0
    temp_min: Optional[float] = None
    temp_max: Optional[float] = None
    power_sum: float = 0.0
    power_cnt: int = 0
    power_min: Optional[float] = None
    power_max: Optional[float] = None
    xid_max: Optional[int] = None
    ecc_max: Optional[int] = None
    sample_count: int = 0


@dataclass
class _NodeMinuteBucket:
    bucket_time: datetime
    host: str
    cpu_sum: float = 0.0
    cpu_cnt: int = 0
    cpu_max: Optional[float] = None
    mem_pct_sum: float = 0.0
    mem_pct_cnt: int = 0
    mem_pct_max: Optional[float] = None
    disk_pct_sum: float = 0.0
    disk_pct_cnt: int = 0
    disk_pct_max: Optional[float] = None
    net_rx_bps_sum: float = 0.0
    net_rx_bps_cnt: int = 0
    net_tx_bps_sum: float = 0.0
    net_tx_bps_cnt: int = 0
    load_1m_sum: float = 0.0
    load_1m_cnt: int = 0
    sample_count: int = 0


class HardwareStats:
    """In-memory 1-minute aggregator for GPU and Node host telemetry with at-least-once flush."""

    _GPU_TRACK_KEYS = (
        "sample_count", "util_sum", "util_cnt", "mem_pct_sum", "mem_pct_cnt",
        "mem_used_mib_sum", "mem_used_mib_cnt", "temp_sum", "temp_cnt",
        "power_sum", "power_cnt",
    )
    _NODE_TRACK_KEYS = (
        "sample_count", "cpu_sum", "cpu_cnt", "mem_pct_sum", "mem_pct_cnt",
        "disk_pct_sum", "disk_pct_cnt", "net_rx_bps_sum", "net_rx_bps_cnt",
        "net_tx_bps_sum", "net_tx_bps_cnt", "load_1m_sum", "load_1m_cnt",
    )

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Optional[Callable[[], datetime]] = None,
    ) -> None:
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = threading.Lock()
        self._gpu_buckets: dict[tuple[datetime, str, int], _GpuMinuteBucket] = {}
        self._node_buckets: dict[tuple[datetime, str], _NodeMinuteBucket] = {}
        self._gpu_stored: dict[tuple[datetime, str, int], dict] = {}
        self._node_stored: dict[tuple[datetime, str], dict] = {}
        self._gpu_inflight: dict[tuple[datetime, str, int], tuple[float, dict]] = {}
        self._node_inflight: dict[tuple[datetime, str], tuple[float, dict]] = {}
        self._prev_net: dict[str, tuple[float, Optional[float], Optional[float]]] = {}

    def _bucket_time(self, now: Optional[float | datetime] = None) -> datetime:
        if isinstance(now, datetime):
            if now.tzinfo is not None:
                now = now.astimezone(timezone.utc).replace(tzinfo=None)
            return now.replace(second=0, microsecond=0)
        if self._wall_clock is not None:
            dt = self._wall_clock()
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt.replace(second=0, microsecond=0)
        if now is not None and now > 1_000_000_000:
            return datetime.fromtimestamp(now, tz=timezone.utc).replace(tzinfo=None, second=0, microsecond=0)
        return datetime.now(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)

    def record_gpu_sample(self, host: str, gpus: list[dict], now: Optional[float | datetime] = None) -> None:
        if not gpus:
            return
        b_time = self._bucket_time(now)
        with self._lock:
            for g in gpus:
                idx = _to_int(g.get("index"))
                if idx is None:
                    continue
                key = (b_time, host, idx)
                b = self._gpu_buckets.get(key)
                if b is None:
                    b = _GpuMinuteBucket(bucket_time=b_time, host=host, gpu_index=idx)
                    self._gpu_buckets[key] = b
                if g.get("uuid"):
                    b.uuid = str(g["uuid"])[:128]
                util = _to_float(g.get("util_pct"))
                if util is not None:
                    b.util_sum += util
                    b.util_cnt += 1
                    b.util_min = _opt_min(b.util_min, util)
                    b.util_max = _opt_max(b.util_max, util)
                used = _to_float(g.get("mem_used_mib"))
                total = _to_float(g.get("mem_total_mib"))
                mem_pct = _to_float(g.get("mem_util_pct"))
                if mem_pct is None and used is not None and total:
                    mem_pct = used / total * 100.0
                if mem_pct is not None:
                    b.mem_pct_sum += mem_pct
                    b.mem_pct_cnt += 1
                    b.mem_pct_min = _opt_min(b.mem_pct_min, mem_pct)
                    b.mem_pct_max = _opt_max(b.mem_pct_max, mem_pct)
                if used is not None:
                    b.mem_used_mib_sum += used
                    b.mem_used_mib_cnt += 1
                if total is not None:
                    b.mem_total_mib = total
                temp = _to_float(g.get("temp_c"))
                if temp is not None:
                    b.temp_sum += temp
                    b.temp_cnt += 1
                    b.temp_min = _opt_min(b.temp_min, temp)
                    b.temp_max = _opt_max(b.temp_max, temp)
                power = _to_float(g.get("power_w"))
                if power is not None:
                    b.power_sum += power
                    b.power_cnt += 1
                    b.power_min = _opt_min(b.power_min, power)
                    b.power_max = _opt_max(b.power_max, power)
                xid = _to_int(g.get("xid_error"))
                if xid is not None:
                    b.xid_max = _opt_max_int(b.xid_max, xid)
                ecc = _to_int(g.get("ecc_dbe"))
                if ecc is not None:
                    b.ecc_max = _opt_max_int(b.ecc_max, ecc)
                b.sample_count += 1

    def record_node_sample(self, host: str, node: dict, now: Optional[float | datetime] = None) -> None:
        if not node:
            return
        b_time = self._bucket_time(now)
        mono_now = now if isinstance(now, (int, float)) else self._clock()
        rx_bps = _to_float(node.get("net_rx_bps"))
        tx_bps = _to_float(node.get("net_tx_bps"))
        rx_tot = _to_float(node.get("net_rx_bytes_total"))
        tx_tot = _to_float(node.get("net_tx_bytes_total"))

        with self._lock:
            if (rx_bps is None or tx_bps is None) and (rx_tot is not None or tx_tot is not None):
                prev = self._prev_net.get(host)
                self._prev_net[host] = (mono_now, rx_tot, tx_tot)
                if prev is not None and mono_now > prev[0]:
                    dt = mono_now - prev[0]
                    if rx_bps is None and rx_tot is not None and prev[1] is not None and rx_tot >= prev[1]:
                        rx_bps = (rx_tot - prev[1]) / dt
                    if tx_bps is None and tx_tot is not None and prev[2] is not None and tx_tot >= prev[2]:
                        tx_bps = (tx_tot - prev[2]) / dt

            key = (b_time, host)
            b = self._node_buckets.get(key)
            if b is None:
                b = _NodeMinuteBucket(bucket_time=b_time, host=host)
                self._node_buckets[key] = b
            cpu = _to_float(node.get("cpu_pct"))
            if cpu is not None:
                b.cpu_sum += cpu
                b.cpu_cnt += 1
                b.cpu_max = _opt_max(b.cpu_max, cpu)
            mem_pct = _to_float(node.get("mem_used_pct"))
            if mem_pct is not None:
                b.mem_pct_sum += mem_pct
                b.mem_pct_cnt += 1
                b.mem_pct_max = _opt_max(b.mem_pct_max, mem_pct)
            disk_pct = _to_float(node.get("disk_pct"))
            if disk_pct is None and isinstance(node.get("disk"), dict):
                disk_pct = _to_float(node["disk"].get("used_pct"))
            if disk_pct is not None:
                b.disk_pct_sum += disk_pct
                b.disk_pct_cnt += 1
                b.disk_pct_max = _opt_max(b.disk_pct_max, disk_pct)
            if rx_bps is not None:
                b.net_rx_bps_sum += rx_bps
                b.net_rx_bps_cnt += 1
            if tx_bps is not None:
                b.net_tx_bps_sum += tx_bps
                b.net_tx_bps_cnt += 1
            load1 = _to_float(node.get("load1"))
            if load1 is not None:
                b.load_1m_sum += load1
                b.load_1m_cnt += 1
            b.sample_count += 1

    def _gpu_delta_locked(self, b: _GpuMinuteBucket) -> Optional[tuple[dict, dict]]:
        key = (b.bucket_time, b.host, b.gpu_index)
        stored = self._gpu_stored.get(key, {})
        d_samples = b.sample_count - int(stored.get("sample_count", 0))
        if d_samples <= 0:
            return None
        track: dict = {"sample_count": d_samples}
        for k in self._GPU_TRACK_KEYS[1:]:
            val = getattr(b, k) - stored.get(k, 0 if k.endswith("_cnt") else 0.0)
            track[k] = max(0, val) if k.endswith("_cnt") else max(0.0, val)

        def avg(s_k: str, c_k: str) -> Optional[float]:
            c = track[c_k]
            return round(track[s_k] / c, 3) if c > 0 else None

        row = {
            "bucket_time": b.bucket_time,
            "host": b.host,
            "gpu_index": b.gpu_index,
            "uuid": b.uuid,
            "util_min": round(b.util_min, 3) if b.util_min is not None else None,
            "util_avg": avg("util_sum", "util_cnt"),
            "util_max": round(b.util_max, 3) if b.util_max is not None else None,
            "mem_pct_min": round(b.mem_pct_min, 3) if b.mem_pct_min is not None else None,
            "mem_pct_avg": avg("mem_pct_sum", "mem_pct_cnt"),
            "mem_pct_max": round(b.mem_pct_max, 3) if b.mem_pct_max is not None else None,
            "mem_used_mib_avg": avg("mem_used_mib_sum", "mem_used_mib_cnt"),
            "mem_total_mib": round(b.mem_total_mib, 3) if b.mem_total_mib is not None else None,
            "temp_min": round(b.temp_min, 3) if b.temp_min is not None else None,
            "temp_avg": avg("temp_sum", "temp_cnt"),
            "temp_max": round(b.temp_max, 3) if b.temp_max is not None else None,
            "power_min": round(b.power_min, 3) if b.power_min is not None else None,
            "power_avg": avg("power_sum", "power_cnt"),
            "power_max": round(b.power_max, 3) if b.power_max is not None else None,
            "xid_max": b.xid_max,
            "ecc_max": b.ecc_max,
            "sample_count": d_samples,
        }
        return row, track

    def _node_delta_locked(self, b: _NodeMinuteBucket) -> Optional[tuple[dict, dict]]:
        key = (b.bucket_time, b.host)
        stored = self._node_stored.get(key, {})
        d_samples = b.sample_count - int(stored.get("sample_count", 0))
        if d_samples <= 0:
            return None
        track: dict = {"sample_count": d_samples}
        for k in self._NODE_TRACK_KEYS[1:]:
            val = getattr(b, k) - stored.get(k, 0 if k.endswith("_cnt") else 0.0)
            track[k] = max(0, val) if k.endswith("_cnt") else max(0.0, val)

        def avg(s_k: str, c_k: str) -> Optional[float]:
            c = track[c_k]
            return round(track[s_k] / c, 3) if c > 0 else None

        row = {
            "bucket_time": b.bucket_time,
            "host": b.host,
            "cpu_avg": avg("cpu_sum", "cpu_cnt"),
            "cpu_max": round(b.cpu_max, 3) if b.cpu_max is not None else None,
            "mem_pct_avg": avg("mem_pct_sum", "mem_pct_cnt"),
            "mem_pct_max": round(b.mem_pct_max, 3) if b.mem_pct_max is not None else None,
            "disk_pct_avg": avg("disk_pct_sum", "disk_pct_cnt"),
            "disk_pct_max": round(b.disk_pct_max, 3) if b.disk_pct_max is not None else None,
            "net_rx_bps_avg": avg("net_rx_bps_sum", "net_rx_bps_cnt"),
            "net_tx_bps_avg": avg("net_tx_bps_sum", "net_tx_bps_cnt"),
            "load_1m_avg": avg("load_1m_sum", "load_1m_cnt"),
            "sample_count": d_samples,
        }
        return row, track

    def take_hw_rollups(self) -> tuple[list[dict], list[dict]]:
        now = time.time()
        with self._lock:
            self._gpu_inflight = {k: v for k, v in self._gpu_inflight.items() if now - v[0] < ROLLUP_INFLIGHT_TTL_S}
            self._node_inflight = {k: v for k, v in self._node_inflight.items() if now - v[0] < ROLLUP_INFLIGHT_TTL_S}
            gpu_rows: list[dict] = []
            for key, b in self._gpu_buckets.items():
                if key in self._gpu_inflight:
                    continue
                res = self._gpu_delta_locked(b)
                if res is not None:
                    row, track = res
                    self._gpu_inflight[key] = (now, track)
                    gpu_rows.append(row)
            node_rows: list[dict] = []
            for key, b in self._node_buckets.items():
                if key in self._node_inflight:
                    continue
                res = self._node_delta_locked(b)
                if res is not None:
                    row, track = res
                    self._node_inflight[key] = (now, track)
                    node_rows.append(row)
            return gpu_rows, node_rows

    def confirm_hw_rollups(self, gpu_rows: list[dict], node_rows: list[dict]) -> None:
        with self._lock:
            for r in gpu_rows:
                key = (r["bucket_time"], r["host"], r["gpu_index"])
                inflight = self._gpu_inflight.pop(key, None)
                if inflight:
                    _, track = inflight
                    stored = self._gpu_stored.setdefault(key, {})
                    for k, v in track.items():
                        stored[k] = stored.get(k, 0 if k.endswith("_cnt") or k == "sample_count" else 0.0) + v
            for r in node_rows:
                key = (r["bucket_time"], r["host"])
                inflight = self._node_inflight.pop(key, None)
                if inflight:
                    _, track = inflight
                    stored = self._node_stored.setdefault(key, {})
                    for k, v in track.items():
                        stored[k] = stored.get(k, 0 if k.endswith("_cnt") or k == "sample_count" else 0.0) + v
            self._evict_hw_locked()

    def release_hw_rollups(self, gpu_rows: list[dict], node_rows: list[dict]) -> None:
        with self._lock:
            for r in gpu_rows:
                self._gpu_inflight.pop((r["bucket_time"], r["host"], r["gpu_index"]), None)
            for r in node_rows:
                self._node_inflight.pop((r["bucket_time"], r["host"]), None)

    def _evict_hw_locked(self) -> None:
        cur_min = self._bucket_time()
        for key in [k for k, b in self._gpu_buckets.items()
                    if k[0] < cur_min and k not in self._gpu_inflight
                    and b.sample_count <= int(self._gpu_stored.get(k, {}).get("sample_count", 0))]:
            del self._gpu_buckets[key]
            self._gpu_stored.pop(key, None)
        for key in [k for k, b in self._node_buckets.items()
                    if k[0] < cur_min and k not in self._node_inflight
                    and b.sample_count <= int(self._node_stored.get(k, {}).get("sample_count", 0))]:
            del self._node_buckets[key]
            self._node_stored.pop(key, None)

    def snapshot_open_hw(
        self,
        host: Optional[str] = None,
        gpu_index: Optional[int] = None,
        since: Optional[datetime] = None,
    ) -> tuple[list[dict], list[dict]]:
        with self._lock:
            gpus: list[dict] = []
            for key, b in self._gpu_buckets.items():
                if host is not None and b.host != host:
                    continue
                if gpu_index is not None and b.gpu_index != gpu_index:
                    continue
                if since is not None and b.bucket_time < since:
                    continue
                res = self._gpu_delta_locked(b)
                if res is not None:
                    gpus.append(res[0])
            nodes: list[dict] = []
            for key, b in self._node_buckets.items():
                if host is not None and b.host != host:
                    continue
                if since is not None and b.bucket_time < since:
                    continue
                res = self._node_delta_locked(b)
                if res is not None:
                    nodes.append(res[0])
            return gpus, nodes

    def clear_hw_rollups(self) -> None:
        with self._lock:
            self._gpu_buckets.clear()
            self._node_buckets.clear()
            self._gpu_stored.clear()
            self._node_stored.clear()
            self._gpu_inflight.clear()
            self._node_inflight.clear()
            self._prev_net.clear()


GpuNodeMinuteAggregator = HardwareStats

_HW_STATS: HardwareStats | None = None
_HW_LOCK = threading.Lock()


def get_hardware_stats() -> HardwareStats:
    global _HW_STATS
    if _HW_STATS is None:
        with _HW_LOCK:
            if _HW_STATS is None:
                _HW_STATS = HardwareStats()
    return _HW_STATS


_H1S_SUM = ("requests", "errors", "tokens", "deltas", "rps", "tok_s", "delta_s")
_H1S_MEAN = ("ttft_p50_ms", "ttft_p90_ms", "ttft_avg_ms", "itl_ms")
_H1S_GAUGE = ("server_running", "server_waiting", "kv_cache_pct")


def merge_1s_history(local: list[dict], remotes: list[list[dict]]) -> list[dict]:
    """Merge per-second windows of several replicas, aligned by timestamp.

    Counts and rates are summed; latencies are the mean of the replicas that saw a
    sample in that second; server gauges come from whichever replica scraped
    (only the leader does), first non-null wins. Points a remote has not published
    yet (its snapshot is up to a second old) keep the local value.
    """
    if not remotes:
        return local
    by_key: dict[tuple, dict] = {}
    order: list[tuple] = []
    for rows in [local, *remotes]:
        for m in rows or []:
            key = (m.get("server"), m.get("model"))
            if key not in by_key:
                by_key[key] = {**m, "series": [dict(p) for p in m.get("series") or []]}
                order.append(key)
                continue
            acc = by_key[key]
            idx = {p.get("timestamp"): p for p in acc["series"]}
            for p in m.get("series") or []:
                q = idx.get(p.get("timestamp"))
                if q is None:
                    continue  # outside the local window: the local clock decides the window
                for f in _H1S_SUM:
                    if p.get(f) is not None:
                        q[f] = (q.get(f) or 0) + p[f]
                for f in _H1S_MEAN:
                    a, b = q.get(f), p.get(f)
                    if b is not None:
                        q[f] = b if a is None else round((a + b) / 2, 1)
                for f in _H1S_GAUGE:
                    if q.get(f) is None and p.get(f) is not None:
                        q[f] = p[f]
    out = []
    for key in order:
        m = by_key[key]
        pts = m["series"]
        if isinstance(m.get("summary"), dict) and pts:
            m["summary"] = {**m["summary"], "peak_rps": float(max(p.get("requests") or 0 for p in pts))}
        out.append(m)
    return out
