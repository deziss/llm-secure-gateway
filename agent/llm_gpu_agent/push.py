"""Push mode transport and bounded on-disk spool for llm-gpu-agent 2.1.0.

When ``GPU_AGENT_PUSH_URL`` and ``GPU_AGENT_PUSH_TOKEN`` are configured,
``_PushWorker`` batches queued samples from ``AgentState``, gzip-compresses the
JSON payload, and POSTs it to the gateway ingest endpoint. During gateway
outages, failed batches are spooled to a bounded FIFO directory on disk and
drained oldest-first upon recovery with exponential backoff.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import __version__
from .loopback import NoRedirect

logger = logging.getLogger("llm_gpu_agent.push")

DEFAULT_PUSH_INTERVAL = 5.0
DEFAULT_PUSH_BATCH_MAX = 30
DEFAULT_SPOOL_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
DEFAULT_BACKOFF_BASE = 2.0
DEFAULT_BACKOFF_MAX = 60.0
DEFAULT_PUSH_TIMEOUT = 10.0
MAX_ACK_BYTES = 64 * 1024

SenderFn = Callable[[str, bytes, dict[str, str]], tuple[int, bytes]]


def _private_dir(directory: Path) -> Path:
    """Create ``directory`` 0700, or fall back to a fresh private temp dir.

    The spool lives under the shared temp dir by default, so another local
    user could pre-create it (or a symlink) to read or plant batches. Only a
    real directory owned by this user is used; it is tightened to 0700.
    """
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        st = os.lstat(directory)
        if not stat.S_ISDIR(st.st_mode) or (hasattr(os, "getuid") and st.st_uid != os.getuid()):
            raise PermissionError(f"spool dir {directory} is not a directory owned by this user")
        if stat.S_IMODE(st.st_mode) & 0o077:
            os.chmod(directory, 0o700)
        return directory
    except OSError as exc:
        fallback = Path(tempfile.mkdtemp(prefix="llm-gpu-agent-spool-"))
        logger.warning("%s; spooling to %s instead", exc, fallback)
        return fallback


class DiskSpool:
    """Bounded FIFO on-disk spool directory for failed push batches.

    Each batch is stored as ``{seq:020d}_{counter:08d}.json``. When adding a
    batch would exceed ``max_bytes``, the oldest files are evicted first so the
    directory never exceeds the configured cap.
    """

    def __init__(self, directory: str | Path, max_bytes: int = DEFAULT_SPOOL_MAX_BYTES) -> None:
        self.directory = _private_dir(Path(directory))
        self.max_bytes = max(0, int(max_bytes))
        self._lock = threading.Lock()
        self._counter = 0
        self._remove_stale_tmp()

    def _remove_stale_tmp(self) -> None:
        """Drop half-written files left by a crash.

        Their names repeat (a container's agent is always pid 1), so a leftover would make
        the O_EXCL create in ``enqueue`` fail and lose that batch.
        """
        for path in self.directory.glob(".tmp_*.json"):
            try:
                path.unlink()
            except OSError:
                pass

    def _files_locked(self) -> list[Path]:
        if not self.directory.exists():
            return []
        files = [
            p for p in self.directory.iterdir()
            if p.is_file() and p.name.endswith(".json") and not p.name.startswith(".")
        ]
        files.sort(key=lambda p: p.name)
        return files

    def total_bytes(self) -> int:
        with self._lock:
            return sum(self._safe_size(p) for p in self._files_locked())

    def count(self) -> int:
        with self._lock:
            return len(self._files_locked())

    @staticmethod
    def _safe_size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def enqueue(self, payload: dict[str, Any]) -> bool:
        """Serialize and write ``payload`` to spool, evicting oldest entries FIFO if needed.

        Returns False when the batch could not be stored (too large, or the disk refused it).
        """
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        size = len(raw)
        if self.max_bytes <= 0 or size > self.max_bytes:
            logger.warning("spool batch (%d bytes) exceeds max_bytes (%d); dropping", size, self.max_bytes)
            return False

        seq = int(payload.get("seq") or 0)
        with self._lock:
            files = self._files_locked()
            total = sum(self._safe_size(p) for p in files)
            while files and total + size > self.max_bytes:
                victim = files.pop(0)
                vsize = self._safe_size(victim)
                try:
                    victim.unlink()
                    total = max(0, total - vsize)
                except OSError:
                    break

            self._counter += 1
            final_name = f"{seq:020d}_{self._counter:08d}.json"
            tmp_path = self.directory / f".tmp_{os.getpid()}_{self._counter}.json"
            final_path = self.directory / final_name
            # O_EXCL|O_NOFOLLOW: never write through a planted file or symlink.
            try:
                fd = os.open(
                    tmp_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw)
                os.replace(tmp_path, final_path)
            except OSError as exc:  # disk full, read-only fs: lose this batch, not the rest
                logger.warning("cannot spool batch seq=%s: %s", seq, exc)
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
                return False
            return True

    def peek_oldest(self) -> tuple[Path, dict[str, Any]] | None:
        """Return ``(path, decoded_payload)`` for the oldest spooled batch, or None."""
        with self._lock:
            for path in self._files_locked():
                try:
                    data = json.loads(path.read_bytes().decode("utf-8"))
                    if isinstance(data, dict):
                        return path, data
                except (OSError, ValueError):
                    logger.warning("removing corrupt spool file %s", path.name)
                try:
                    path.unlink()
                except OSError:
                    pass
        return None

    def remove(self, path: Path) -> None:
        """Delete a spooled batch after successful delivery or permanent rejection."""
        with self._lock:
            try:
                path.unlink()
            except FileNotFoundError:
                pass


def _default_http_sender(timeout: float = DEFAULT_PUSH_TIMEOUT) -> SenderFn:
    # Proxies stay honoured (the gateway may sit behind one). Redirects are refused: urllib would
    # turn the POST into a GET and replay the Authorization header to whatever host was named.
    opener = urllib.request.build_opener(NoRedirect())

    def _send(url: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with opener.open(req, timeout=timeout) as resp:
                return int(resp.status), resp.read(MAX_ACK_BYTES)
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read(MAX_ACK_BYTES)
            except Exception:
                err_body = b""
            return int(exc.code), err_body

    return _send


class _PushWorker(threading.Thread):
    """Background worker that batches AgentState samples and pushes gzipped JSON to the gateway."""

    def __init__(
        self,
        state: Any,
        push_url: str,
        push_token: str,
        host: str,
        *,
        interval: float = DEFAULT_PUSH_INTERVAL,
        batch_max: int = DEFAULT_PUSH_BATCH_MAX,
        spool_dir: Optional[str | Path] = None,
        spool_max_bytes: int = DEFAULT_SPOOL_MAX_BYTES,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_max: float = DEFAULT_BACKOFF_MAX,
        timeout: float = DEFAULT_PUSH_TIMEOUT,
        sender: Optional[SenderFn] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(name="gpu-push-worker", daemon=True)
        self.state = state
        self.push_url = push_url
        self.push_token = push_token
        self.host = host
        self.interval = max(0.1, float(interval))
        self.batch_max = max(1, int(batch_max))
        self.backoff_base = max(0.1, float(backoff_base))
        self.backoff_max = max(self.backoff_base, float(backoff_max))
        self.clock = clock
        self._sender = sender or _default_http_sender(timeout=timeout)
        resolved_dir = spool_dir or os.path.join(
            tempfile.gettempdir(),
            f"llm-gpu-agent-spool-{os.getuid()}" if hasattr(os, "getuid") else "llm-gpu-agent-spool",
        )
        self.spool = DiskSpool(resolved_dir, max_bytes=spool_max_bytes)

        self._stop_evt = threading.Event()
        self._failures = 0
        self._next_attempt_at = 0.0
        self.last_ack_seq: Optional[int] = None

    def build_payload(self, samples: list[dict[str, Any]]) -> dict[str, Any]:
        """Wrap a batch of samples into the push envelope."""
        return {
            "host": self.host,
            "agent_version": __version__,
            "sent_at": datetime.now(timezone.utc).isoformat(),
            **self._batch_fields(samples),
        }

    @staticmethod
    def _batch_fields(samples: list[dict[str, Any]]) -> dict[str, Any]:
        """The envelope fields that depend on which samples the batch holds."""
        return {"seq": max((int(s.get("seq") or 0) for s in samples), default=0),
                "samples": samples}

    def _headers(self) -> dict[str, str]:
        return {
            "Content-Encoding": "gzip",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.push_token}",
            "X-Agent-Version": __version__,
        }

    def _post_payload(self, payload: dict[str, Any]) -> tuple[str, Optional[dict[str, Any]]]:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        compressed = gzip.compress(raw)
        try:
            status, body = self._sender(self.push_url, compressed, self._headers())
        except Exception as exc:
            logger.warning("push POST failed (%s): %s", type(exc).__name__, exc)
            return "retry", None

        if 200 <= status < 300:
            parsed: Optional[dict[str, Any]] = None
            if body:
                try:
                    obj = json.loads(body.decode("utf-8"))
                    if isinstance(obj, dict):
                        parsed = obj
                except ValueError:
                    parsed = None
            return "ok", parsed

        if status == 413 and len(payload.get("samples") or []) > 1:
            return self._post_halves(payload)

        if status in (400, 413, 422):
            logger.warning("push rejected permanently with HTTP %d; dropping batch seq=%s", status, payload.get("seq"))
            return "drop", None

        logger.warning("push returned HTTP %d; will retry with backoff", status)
        return "retry", None

    def _post_halves(self, payload: dict[str, Any]) -> tuple[str, Optional[dict[str, Any]]]:
        """Resend a batch the gateway called too large as two smaller ones, oldest first.

        If the second half has to be retried, the caller keeps the whole batch and the gateway
        ignores the first half by its already acknowledged ``seq``.
        """
        samples = payload["samples"]
        middle = len(samples) // 2
        first, ack = self._post_payload({**payload, **self._batch_fields(samples[:middle])})
        if first == "retry":
            return first, ack
        second, second_ack = self._post_payload({**payload, **self._batch_fields(samples[middle:])})
        if second == "retry":
            return second, second_ack
        return ("ok" if "ok" in (first, second) else "drop"), second_ack or ack

    def _apply_ack(self, ack: Optional[dict[str, Any]]) -> None:
        if not ack:
            return
        if ack.get("ack_seq") is not None:
            try:
                self.last_ack_seq = int(ack["ack_seq"])
            except (TypeError, ValueError):
                pass
        nxt = ack.get("next_interval_s")
        if nxt is not None:
            try:
                self.interval = max(0.1, min(300.0, float(nxt)))
            except (TypeError, ValueError):
                pass

    def _record_failure(self) -> None:
        self._failures += 1
        delay = min(self.backoff_max, self.backoff_base * (2 ** (self._failures - 1)))
        self._next_attempt_at = self.clock() + delay

    def _drain_state_batches(self) -> list[dict[str, Any]]:
        batches: list[dict[str, Any]] = []
        while True:
            samples = self.state.drain_samples(self.batch_max)
            if not samples:
                break
            batches.append(self.build_payload(samples))
        return batches

    def flush_once(self) -> None:
        """Drain queued samples and spooled batches, applying backoff and spooling on failure."""
        new_batches = self._drain_state_batches()
        now = self.clock()
        if now < self._next_attempt_at:
            for batch in new_batches:
                self.spool.enqueue(batch)
            return

        # 1. Drain oldest spooled batches first on recovery.
        while not self._stop_evt.is_set():
            entry = self.spool.peek_oldest()
            if entry is None:
                break
            path, spooled_payload = entry
            outcome, ack = self._post_payload(spooled_payload)
            if outcome == "ok":
                self.spool.remove(path)
                self._failures = 0
                self._next_attempt_at = 0.0
                self._apply_ack(ack)
            elif outcome == "drop":
                self.spool.remove(path)
            else:
                self._record_failure()
                for batch in new_batches:
                    self.spool.enqueue(batch)
                return

        # 2. Send newly collected batches.
        for idx, batch in enumerate(new_batches):
            if self._stop_evt.is_set():
                for rem in new_batches[idx:]:
                    self.spool.enqueue(rem)
                return
            outcome, ack = self._post_payload(batch)
            if outcome == "ok":
                self._failures = 0
                self._next_attempt_at = 0.0
                self._apply_ack(ack)
            elif outcome == "drop":
                continue
            else:
                self._record_failure()
                for rem in new_batches[idx:]:
                    self.spool.enqueue(rem)
                return

    def run(self) -> None:
        while not self._stop_evt.is_set():
            try:
                self.flush_once()
            except Exception:
                logger.exception("push worker tick failed")
            now = self.clock()
            wait_s = self.interval
            if self._next_attempt_at > now:
                wait_s = max(0.05, self._next_attempt_at - now)
            self._stop_evt.wait(wait_s)
        try:
            self.flush_once()  # stopping: nothing is sent, samples still in memory go to the spool
        except Exception:
            logger.exception("could not spool pending samples on shutdown")

    def stop(self) -> None:
        self._stop_evt.set()
