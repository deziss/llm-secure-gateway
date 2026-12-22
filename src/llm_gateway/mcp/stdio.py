"""Sandboxed stdio JSON-RPC 2.0 upstream bridge for MCP servers.

OFF by default. Operators must explicitly opt in with:
- ``MCP_ALLOW_STDIO_UPSTREAMS=true`` (also accepts ``1`` / ``yes``)
- ``MCP_STDIO_ALLOWED_COMMANDS=cmd1,/abs/path/to/cmd2,...`` (allowlist; empty rejects all)

Subprocesses are always launched with ``asyncio.create_subprocess_exec`` (never a
shell) and a minimal sanitized environment containing only ``PATH``, ``LANG``,
``LC_ALL``, ``HOME``, and ``TMPDIR`` plus explicitly configured ``stdio_env``
entries stored encrypted in ``McpServer.secrets_enc``.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import logging
import os
from typing import Any, Optional

from . import protocol as p
from .upstream_auth import decrypt_secrets

logger = logging.getLogger(__name__)

# Minimal environment inherited from the gateway process.
ALLOWED_ENV_KEYS = frozenset({"PATH", "LANG", "LC_ALL", "HOME", "TMPDIR"})

# Stdio configuration keys stored in McpServer.auth_config (non-secret).
STDIO_CONFIG_KEYS = ("stdio_command", "stdio_args", "stdio_cwd")


class StdioUpstreamError(Exception):
    """Error raised when a stdio MCP upstream is disabled, disallowed, or fails."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 502,
        rpc_error: Optional[dict] = None,
        disabled: bool = False,
    ):
        super().__init__(message)
        self.status = status
        self.rpc_error = rpc_error
        self.disabled = disabled


def stdio_enabled() -> bool:
    """Return True only when ``MCP_ALLOW_STDIO_UPSTREAMS`` is explicitly enabled."""
    return os.getenv("MCP_ALLOW_STDIO_UPSTREAMS", "false").strip().lower() in ("1", "true", "yes")


def stdio_allowed_commands() -> list[str]:
    """Parse ``MCP_STDIO_ALLOWED_COMMANDS`` as a comma-separated list of commands/paths."""
    raw = os.getenv("MCP_STDIO_ALLOWED_COMMANDS", "")
    return [item.strip() for item in raw.split(",") if item.strip()]


def _command_matches_allowlist(command: str, allowed: list[str]) -> bool:
    cmd_base = os.path.basename(command)
    cmd_has_sep = os.sep in command or (os.altsep is not None and os.altsep in command)
    cmd_real = os.path.realpath(command) if cmd_has_sep else None

    for entry in allowed:
        if command == entry:
            return True
        entry_has_sep = os.sep in entry or (os.altsep is not None and os.altsep in entry)
        if entry_has_sep:
            if cmd_real is not None and cmd_real == os.path.realpath(entry):
                return True
        else:
            if cmd_base == entry:
                return True
    return False


def validate_stdio_command(
    command: Optional[str],
    args: Optional[list[str]] = None,
    cwd: Optional[str] = None,
) -> tuple[str, list[str], Optional[str]]:
    """Validate stdio enablement, allowlist, command, args, and cwd.

    Raises :class:`StdioUpstreamError` with HTTP-appropriate ``status`` (403 for
    disabled/allowlist failures, 400 for invalid input).
    """
    if not stdio_enabled():
        raise StdioUpstreamError(
            "Stdio MCP upstreams are disabled. Set MCP_ALLOW_STDIO_UPSTREAMS=true to enable.",
            status=403,
            disabled=True,
        )

    if not isinstance(command, str) or not command.strip():
        raise StdioUpstreamError("stdio_command is required and must be a non-empty string", status=400)
    cmd = command.strip()
    if any(ch in cmd for ch in ("\x00", "\r", "\n")):
        raise StdioUpstreamError("stdio_command contains invalid control characters", status=400)

    allowed = stdio_allowed_commands()
    if not allowed:
        raise StdioUpstreamError(
            "MCP_STDIO_ALLOWED_COMMANDS is empty; set an explicit comma-separated command allowlist to use stdio MCP upstreams.",
            status=403,
        )
    if not _command_matches_allowlist(cmd, allowed):
        raise StdioUpstreamError(
            f"stdio_command '{cmd}' is not in MCP_STDIO_ALLOWED_COMMANDS",
            status=403,
        )

    clean_args: list[str] = []
    if args is not None:
        if not isinstance(args, (list, tuple)):
            raise StdioUpstreamError("stdio_args must be a list of strings", status=400)
        for idx, arg in enumerate(args):
            if not isinstance(arg, str):
                raise StdioUpstreamError(f"stdio_args[{idx}] must be a string", status=400)
            if "\x00" in arg:
                raise StdioUpstreamError(f"stdio_args[{idx}] contains a NUL byte", status=400)
            clean_args.append(arg)

    clean_cwd: Optional[str] = None
    if cwd is not None and cwd != "":
        if not isinstance(cwd, str) or "\x00" in cwd or "\r" in cwd or "\n" in cwd:
            raise StdioUpstreamError("stdio_cwd must be a valid directory path", status=400)
        clean_cwd = cwd.strip()
        if not os.path.isdir(clean_cwd):
            raise StdioUpstreamError(f"stdio_cwd '{clean_cwd}' does not exist or is not a directory", status=400)

    return cmd, clean_args, clean_cwd


def validate_stdio_env(env: Optional[dict[str, Any]]) -> dict[str, str]:
    """Validate explicit env vars for a stdio subprocess."""
    if env is None:
        return {}
    if not isinstance(env, dict):
        raise StdioUpstreamError("stdio_env must be an object mapping variable names to strings", status=400)
    out: dict[str, str] = {}
    for k, v in env.items():
        if not isinstance(k, str) or not k or "=" in k or any(ch in k for ch in ("\x00", "\r", "\n")):
            raise StdioUpstreamError(f"Invalid stdio_env key: {k!r}", status=400)
        if not isinstance(v, str) or "\x00" in v:
            raise StdioUpstreamError(f"Invalid stdio_env value for '{k}': must be a string without NUL bytes", status=400)
        out[k] = v
    return out


def build_sanitized_env(extra_env: Optional[dict[str, str]] = None) -> dict[str, str]:
    """Return a minimal environment containing only safe base keys plus ``extra_env``.

    Gateway secrets (DATABASE_URL, AUTH_SECRET, ENCRYPTION_KEY, REDIS_URL,
    AWS_*, etc.) are never inherited.
    """
    env: dict[str, str] = {}
    for key in ALLOWED_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    if extra_env:
        for k, v in extra_env.items():
            if isinstance(k, str) and k and "=" not in k and "\x00" not in k and isinstance(v, str) and "\x00" not in v:
                env[k] = v
    return env


def extract_stdio_config(server) -> tuple[str, list[str], Optional[str], dict[str, str]]:
    """Read ``(command, args, cwd, extra_env)`` from an ``McpServer`` row."""
    cfg = server.auth_config or {}
    cmd = cfg.get("stdio_command") or ""
    args = cfg.get("stdio_args") or []
    cwd = cfg.get("stdio_cwd")
    stored = decrypt_secrets(server.secrets_enc) if getattr(server, "secrets_enc", None) else {}
    raw_env = stored.get("stdio_env")
    extra_env = raw_env if isinstance(raw_env, dict) else {}
    return cmd, list(args) if isinstance(args, (list, tuple)) else [], cwd, {
        str(k): str(v) for k, v in extra_env.items() if isinstance(k, str) and isinstance(v, str)
    }


def _env_fingerprint(env: dict[str, str]) -> str:
    canonical = json.dumps(env, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class _StdioProcess:
    """One running stdio MCP subprocess with line-delimited JSON-RPC framing."""

    def __init__(
        self,
        *,
        server_id: int,
        slug: str,
        key: tuple,
        proc: asyncio.subprocess.Process,
        max_response_bytes: int,
    ):
        self.server_id = server_id
        self.slug = slug
        self.key = key
        self.proc = proc
        self.max_response_bytes = max_response_bytes
        self._write_lock = asyncio.Lock()
        self._init_lock = asyncio.Lock()
        self._pending: dict[Any, asyncio.Future[dict]] = {}
        self._initialized = False
        self._init_result: dict = {}
        self._protocol_version: str = p.LATEST_LEGACY
        self._closed = False
        self._last_stderr = bytearray()
        self._reader_task: asyncio.Task = asyncio.create_task(self._read_loop())
        self._stderr_task: Optional[asyncio.Task] = (
            asyncio.create_task(self._stderr_loop()) if proc.stderr is not None else None
        )

    @property
    def alive(self) -> bool:
        return not self._closed and self.proc.returncode is None

    def _stderr_snippet(self) -> str:
        if not self._last_stderr:
            return ""
        text = " ".join(self._last_stderr.decode("utf-8", "replace").split())
        return text[-300:]

    def _fail_all(self, exc: StdioUpstreamError) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    async def _stderr_loop(self) -> None:
        assert self.proc.stderr is not None
        try:
            while True:
                chunk = await self.proc.stderr.read(1024)
                if not chunk:
                    break
                self._last_stderr.extend(chunk)
                if len(self._last_stderr) > 2048:
                    del self._last_stderr[:-2048]
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _read_line_capped(self) -> Optional[bytes]:
        """Read one newline-terminated line, failing if it exceeds ``max_response_bytes``."""
        assert self.proc.stdout is not None
        buf = bytearray()
        limit = self.max_response_bytes
        while True:
            try:
                chunk = await self.proc.stdout.readuntil(b"\n")
            except asyncio.IncompleteReadError as exc:
                if exc.partial:
                    if len(buf) + len(exc.partial) > limit:
                        raise StdioUpstreamError(
                            f"Stdio response line exceeded {limit} bytes"
                        ) from exc
                    buf.extend(exc.partial)
                    return bytes(buf)
                return bytes(buf) if buf else None
            except asyncio.LimitOverrunError as exc:
                # Drain the chunk that exceeded the stream limit to detect oversize lines.
                if exc.consumed + len(buf) > limit:
                    raise StdioUpstreamError(
                        f"Stdio response line exceeded {limit} bytes"
                    ) from exc
                part = await self.proc.stdout.read(exc.consumed)
                buf.extend(part)
                if len(buf) > limit:
                    raise StdioUpstreamError(f"Stdio response line exceeded {limit} bytes") from exc
                continue
            if len(buf) + len(chunk) > limit:
                raise StdioUpstreamError(f"Stdio response line exceeded {limit} bytes")
            buf.extend(chunk)
            return bytes(buf)

    async def _read_loop(self) -> None:
        error: Optional[StdioUpstreamError] = None
        try:
            while not self._closed:
                line = await self._read_line_capped()
                if line is None:
                    rc = self.proc.returncode
                    detail = self._stderr_snippet()
                    msg = f"Stdio MCP subprocess closed stdout unexpectedly (rc={rc})"
                    if detail:
                        msg += f": {detail}"
                    error = StdioUpstreamError(msg)
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    msg = json.loads(stripped)
                except ValueError:
                    logger.debug("mcp stdio (%s): ignoring non-JSON stdout line", self.slug)
                    continue
                if not isinstance(msg, dict):
                    continue
                mid = msg.get("id")
                if mid is not None and ("result" in msg or "error" in msg):
                    fut = self._pending.pop(mid, None)
                    if fut is not None and not fut.done():
                        fut.set_result(msg)
        except asyncio.CancelledError:
            error = StdioUpstreamError("Stdio MCP connection closed")
            raise
        except StdioUpstreamError as exc:
            error = exc
        except Exception as exc:
            detail = self._stderr_snippet()
            msg = f"Stdio MCP reader failed: {type(exc).__name__}"
            if detail:
                msg += f": {detail}"
            error = StdioUpstreamError(msg)
        finally:
            self._closed = True
            self._fail_all(error or StdioUpstreamError("Stdio MCP subprocess closed"))

    async def write_message(self, msg: dict) -> None:
        if not self.alive or self.proc.stdin is None:
            detail = self._stderr_snippet()
            err = f"Stdio MCP subprocess is not running (rc={self.proc.returncode})"
            if detail:
                err += f": {detail}"
            raise StdioUpstreamError(err)
        payload = (json.dumps(msg, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                self.proc.stdin.write(payload)
                await self.proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                self._closed = True
                detail = self._stderr_snippet()
                err = f"Failed writing to stdio MCP subprocess: {type(exc).__name__}"
                if detail:
                    err += f": {detail}"
                raise StdioUpstreamError(err) from exc

    async def send_request(self, msg: dict, timeout_s: float) -> dict:
        mid = msg["id"]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict] = loop.create_future()
        self._pending[mid] = fut
        try:
            await self.write_message(msg)
            return await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.TimeoutError as exc:
            self._pending.pop(mid, None)
            raise StdioUpstreamError("Stdio upstream timed out") from exc
        except BaseException:
            self._pending.pop(mid, None)
            raise

    async def close(self) -> None:
        if self._closed and self.proc.returncode is not None:
            return
        self._closed = True
        self._fail_all(StdioUpstreamError("Stdio MCP connection closed"))

        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()

        if self.proc.stdin is not None and not self.proc.stdin.is_closing():
            try:
                self.proc.stdin.close()
            except Exception:
                pass

        if self.proc.returncode is None:
            try:
                self.proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                try:
                    self.proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(self.proc.wait(), timeout=2.0)
                except (asyncio.TimeoutError, ProcessLookupError):
                    pass

        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass


class McpStdioTransport:
    """Pool of sandboxed stdio MCP subprocesses keyed by ``server.id``."""

    def __init__(self) -> None:
        self._procs: dict[int, _StdioProcess] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._ids = itertools.count(1)

    def _lock(self, server_id: int) -> asyncio.Lock:
        lock = self._locks.get(server_id)
        if lock is None:
            lock = self._locks[server_id] = asyncio.Lock()
        return lock

    async def _get_proc(self, server) -> _StdioProcess:
        raw_cmd, raw_args, raw_cwd, extra_env = extract_stdio_config(server)
        cmd, args, cwd = validate_stdio_command(raw_cmd, raw_args, raw_cwd)
        env_vars = validate_stdio_env(extra_env)
        limit = int(getattr(server, "max_response_bytes", None) or 4 * 1024 * 1024)
        key = (cmd, tuple(args), cwd, _env_fingerprint(env_vars), limit, str(getattr(server, "updated_at", "")))

        existing = self._procs.get(server.id)
        if existing is not None and existing.key == key and existing.alive:
            return existing

        async with self._lock(server.id):
            existing = self._procs.get(server.id)
            if existing is not None and existing.key == key and existing.alive:
                return existing
            if existing is not None:
                self._procs.pop(server.id, None)
                await existing.close()

            # Re-check immediately before spawning.
            cmd, args, cwd = validate_stdio_command(raw_cmd, raw_args, raw_cwd)
            env = build_sanitized_env(env_vars)
            stream_limit = min(max(65536, limit + 1), 64 * 1024 * 1024)
            try:
                proc = await asyncio.create_subprocess_exec(
                    cmd,
                    *args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=cwd,
                    env=env,
                    limit=stream_limit,
                )
            except OSError as exc:
                raise StdioUpstreamError(
                    f"Failed to start stdio MCP subprocess '{cmd}': {exc}",
                    status=502,
                ) from exc

            wrapped = _StdioProcess(
                server_id=server.id,
                slug=server.slug,
                key=key,
                proc=proc,
                max_response_bytes=limit,
            )
            self._procs[server.id] = wrapped
            return wrapped

    async def _ensure_initialized(self, server, proc: _StdioProcess) -> _StdioProcess:
        if proc._initialized:
            return proc
        async with proc._init_lock:
            if proc._initialized:
                return proc
            timeout_s = float(getattr(server, "timeout_s", None) or 30.0)
            init_msg = {
                "jsonrpc": "2.0",
                "id": next(self._ids),
                "method": "initialize",
                "params": {
                    "protocolVersion": p.LATEST_LEGACY,
                    "capabilities": {},
                    "clientInfo": {"name": "llm-secure-gateway", "version": "0"},
                },
            }
            resp = await proc.send_request(init_msg, timeout_s=timeout_s)
            if "error" in resp or "result" not in resp:
                err = resp.get("error") or {}
                raise StdioUpstreamError(
                    f"Stdio upstream initialize failed: {err.get('message', 'error')}",
                    rpc_error=err,
                )
            result = resp.get("result") or {}
            version = result.get("protocolVersion") or p.LATEST_LEGACY
            if version not in p.LEGACY_VERSIONS:
                version = p.LATEST_LEGACY
            proc._protocol_version = version
            proc._init_result = result
            try:
                await proc.write_message({"jsonrpc": "2.0", "method": "notifications/initialized"})
            except StdioUpstreamError:
                logger.debug("mcp stdio: notifications/initialized to %s failed", server.slug)
            proc._initialized = True
            return proc

    def _build_message(self, method: str, params: Optional[dict], extra_meta: Optional[dict]) -> dict:
        params = dict(params or {})
        meta = {
            k: v
            for k, v in (params.get("_meta") or {}).items()
            if not k.startswith("io.modelcontextprotocol/")
        }
        if extra_meta:
            meta.update(extra_meta)
        if meta:
            params["_meta"] = meta
        else:
            params.pop("_meta", None)
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": next(self._ids), "method": method}
        if params:
            msg["params"] = params
        return msg

    async def discover(self, server) -> dict:
        """Start (if needed) and initialize the stdio upstream; return discovery metadata."""
        proc = await self._get_proc(server)
        try:
            await self._ensure_initialized(server, proc)
        except StdioUpstreamError:
            self.forget(server.id)
            raise
        init = proc._init_result or {}
        return {
            "era": p.ERA_LEGACY,
            "version": proc._protocol_version or init.get("protocolVersion") or p.LATEST_LEGACY,
            "server_info": init.get("serverInfo") or {},
            "capabilities": init.get("capabilities") or {},
            "instructions": init.get("instructions"),
        }

    async def request(
        self,
        server,
        method: str,
        params: Optional[dict] = None,
        *,
        extra_meta: Optional[dict] = None,
    ) -> dict:
        """Send one JSON-RPC request over stdio and return its response envelope."""
        proc = await self._get_proc(server)
        timeout_s = float(getattr(server, "timeout_s", None) or 30.0)
        try:
            await self._ensure_initialized(server, proc)
            msg = self._build_message(method, params, extra_meta)
            return await proc.send_request(msg, timeout_s=timeout_s)
        except StdioUpstreamError:
            if not proc.alive:
                self._procs.pop(server.id, None)
                await proc.close()
            raise

    def forget(self, server_id: int) -> None:
        """Terminate and remove any subprocess cached for ``server_id``."""
        proc = self._procs.pop(server_id, None)
        if proc is None:
            return
        try:
            asyncio.get_running_loop().create_task(proc.close())
        except RuntimeError:
            pass

    async def aclose(self) -> None:
        """Terminate all running stdio subprocesses."""
        procs = list(self._procs.values())
        self._procs.clear()
        for proc in procs:
            try:
                await proc.close()
            except Exception:  # pragma: no cover
                pass
