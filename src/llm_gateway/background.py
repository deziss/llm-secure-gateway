"""Background task helpers: tracked fire-and-forget tasks and supervised loops.

``spawn`` replaces bare ``asyncio.create_task`` for fire-and-forget work. The
event loop only holds weak references to tasks, so a task nobody else keeps can
be garbage collected before it finishes.

``TaskSupervisor`` owns the long-running loops started by the app lifespan. A
loop that raises is restarted with exponential backoff instead of staying dead
until the next deploy, and shutdown waits for every loop to unwind so the final
buffer flushes never race a loop that is still writing.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Coroutine, Optional

logger = logging.getLogger(__name__)

_BACKOFF_MIN_S = 1.0
_BACKOFF_MAX_S = 60.0
# A loop that ran this long before failing starts again from the minimum backoff.
_HEALTHY_AFTER_S = 300.0

_tasks: set[asyncio.Task] = set()


def _on_done(task: asyncio.Task) -> None:
    _tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("background task %s failed: %r", task.get_name(), exc)


def spawn(coro: Coroutine[Any, Any, Any], *, name: Optional[str] = None) -> Optional[asyncio.Task]:
    """Run ``coro`` in the background, keeping a reference until it finishes.

    Failures are logged. Returns None (and closes the coroutine) when no event
    loop is running, so synchronous callers need no guard of their own.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        logger.debug("no running event loop; background task %s skipped", name)
        return None
    task = loop.create_task(coro, name=name)
    _tasks.add(task)
    task.add_done_callback(_on_done)
    return task


async def drain(timeout: float = 5.0) -> None:
    """Give this loop's spawned tasks ``timeout`` seconds to finish, then cancel them."""
    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    pending = {t for t in _tasks if t is not current and t.get_loop() is loop}
    if not pending:
        return
    _, late = await asyncio.wait(pending, timeout=timeout)
    if late:
        logger.warning("cancelling %d background task(s) still running at shutdown", len(late))
        for task in late:
            task.cancel()
        await asyncio.wait(late, timeout=1.0)


class TaskSupervisor:
    """Runs named loops, restarting any that raise."""

    def __init__(self, backoff_min: float = _BACKOFF_MIN_S, backoff_max: float = _BACKOFF_MAX_S) -> None:
        self._backoff_min = backoff_min
        self._backoff_max = backoff_max
        self._running: dict[str, asyncio.Task] = {}
        self._failing: set[str] = set()

    def start(self, name: str, factory: Callable[[], Awaitable[Any]]) -> None:
        """Start ``factory()`` and restart it on failure. A normal return ends it."""
        self.adopt(name, asyncio.create_task(self._run(name, factory), name=f"loop:{name}"))

    def adopt(self, name: str, task: Optional[asyncio.Task]) -> None:
        """Track an already running task, so ``stop`` cancels and awaits it."""
        if task is not None:
            self._running[name] = task

    def failing(self) -> list[str]:
        """Names of loops that crashed and are waiting to be restarted."""
        return sorted(self._failing)

    async def _run(self, name: str, factory: Callable[[], Awaitable[Any]]) -> None:
        backoff = self._backoff_min
        while True:
            started = time.monotonic()
            try:
                await factory()
                return
            except Exception:
                if time.monotonic() - started >= _HEALTHY_AFTER_S:
                    backoff = self._backoff_min
                logger.exception("background loop %s crashed; restarting in %.0fs", name, backoff)
            self._failing.add(name)
            await asyncio.sleep(backoff)
            self._failing.discard(name)
            backoff = min(backoff * 2, self._backoff_max)

    async def stop(self, timeout: float = 10.0) -> None:
        """Cancel every loop and wait up to ``timeout`` seconds for them to unwind."""
        tasks = dict(self._running)
        self._running.clear()
        self._failing.clear()
        for task in tasks.values():
            task.cancel()
        if not tasks:
            return
        _, late = await asyncio.wait(tasks.values(), timeout=timeout)
        if late:
            names = sorted(n for n, t in tasks.items() if t in late)
            logger.warning("background loops still running after %.0fs: %s", timeout, ", ".join(names))


supervisor = TaskSupervisor()
