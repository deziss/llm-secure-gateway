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
IDLE_EVICT_S = 120           # a key with nothing in flight and no writes for this long is dropped
MAX_MODELS_PER_SERVER = 200  # model names are client-supplied; overflow shares the "other" key
OVERFLOW_MODEL = "other"
MINUTE_ROLLUP_RETENTION_S = 3600   # keep fully-persisted minute-buckets in memory this long
ROLLUP_INFLIGHT_TTL_S = 300        # a flush that neither confirmed nor released in this long is retried

Key = tuple[str, str, str]  # (server, server_type, model)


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
    ttft_list: list[float] = field(default_factory=list)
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

    def first_token(self, key: Key, now: Optional[float] = None) -> None:
        with self._lock:
            st = self._state(key)
            if st.waiting > 0:
                st.waiting -= 1
            st.generating += 1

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
            if ttft is not None and ttft >= 0 and len(b.ttft) < TTFT_SAMPLES_PER_BUCKET:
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
                mb.ttft_list.append(ttft_ms)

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
            b_time = self._bucket_time(now)
            mb = self._get_or_create_minute_bucket(b_time, server, server_type, model)
            if server_rps is not None:
                mb.server_rps_sum += server_rps
            if server_tok_s is not None:
                mb.server_tok_s_sum += server_tok_s
            if server_running is not None:
                mb.server_running_sum += server_running
            if server_waiting is not None:
                mb.server_waiting_sum += server_waiting
            if kv_cache_pct is not None:
                mb.kv_cache_pct_sum += kv_cache_pct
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
            p50 = round(statistics.median(b.ttft_list), 2) if b.ttft_list else None
            p90 = round(calculate_percentile(b.ttft_list, 0.9), 2) if b.ttft_list else None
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
                "ttft_list": list(b.ttft_list),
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
        now = time.time()
        with self._lock:
            for r in rollups:
                key = (r["bucket_time"], r["server"], r["model"])
                self._rollup_inflight.pop(key, None)
                stored = self._rollup_stored.setdefault(key, {})
                for f in self._ROLLUP_COUNT_FIELDS:
                    stored[f] = stored.get(f, 0) + r[f]
                for f in self._ROLLUP_SUM_FIELDS:
                    stored[f] = stored.get(f, 0.0) + r[f]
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
            # p50/p90 describe the whole-minute sample set, not the delta; the
            # DB keeps the most recent value via COALESCE (approximation).
            if not pending["requests"] and not pending["errors"] and not pending["total_tokens"] \
                    and not pending["ttft_count"] and not pending["samples_count"] \
                    and not pending["server_scrape_count"] and not pending["itl_count"]:
                return None
        return pending

    def _evict_minute_rollups_locked(self) -> None:
        """Bound memory: drop fully-persisted buckets once they age out."""
        now_dt = datetime.now(timezone.utc).replace(tzinfo=None)
        cutoff = now_dt - timedelta(seconds=MINUTE_ROLLUP_RETENTION_S)
        stale = []
        for key, b in self._minute_buckets.items():
            if key[0] >= cutoff or key in self._rollup_inflight:
                continue
            if self._pending_locked(b) is None:
                stale.append(key)
        for key in stale:
            del self._minute_buckets[key]
            self._rollup_stored.pop(key, None)

    def get_1s_history(
        self,
        server: Optional[str] = None,
        model: Optional[str] = None,
        now: Optional[float] = None,
    ) -> list[dict]:
        now = self.now() if now is None else now
        cur_sec = int(now)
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

                points = []
                for s in range(cur_sec - (WINDOW_S - 1), cur_sec + 1):
                    b = st.buckets[s % WINDOW_S]
                    if b.sec == s:
                        p_req = b.requests
                        p_err = b.errors
                        p_tok = b.out_tokens
                        p_del = b.deltas
                        p_tps = round(b.decode_tps_sum / b.decode_n, 2) if b.decode_n else 0.0
                        p_p50 = round(statistics.median(b.ttft) * 1000, 1) if b.ttft else None
                        p_p90 = round(calculate_percentile([t * 1000 for t in b.ttft], 0.9), 1) if b.ttft else None
                    else:
                        p_req = 0
                        p_err = 0
                        p_tok = 0
                        p_del = 0
                        p_tps = 0.0
                        p_p50 = None
                        p_p90 = None

                    points.append({
                        "sec_offset": s - cur_sec,
                        "requests": p_req,
                        "errors": p_err,
                        "tokens": p_tok,
                        "deltas": p_del,
                        "rps": float(p_req),
                        "tok_s": p_tps,
                        "delta_s": float(p_del),
                        "ttft_p50_ms": p_p50,
                        "ttft_p90_ms": p_p90,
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
