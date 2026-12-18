"""Registry of the app's long-running background tasks.

asyncio keeps only a weak reference to a task, and an exception in a task nobody awaits is
reported (if at all) only when the task is garbage collected. Starting every task here keeps
a strong reference, logs a failure with the task's name as soon as it happens, and gives the
shutdown one place that cancels everything.
"""

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

logger = logging.getLogger(__name__)


class BackgroundTasks:
    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task[None]] = {}

    def start(self, name: str, coroutine: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Runs `coroutine` as a task named `name`; names are unique among running tasks."""
        existing = self._tasks.get(name)
        if existing is not None and not existing.done():
            # Closed, so Python does not also warn that the coroutine was never awaited.
            coroutine.close()
            raise ValueError(f"Background task {name!r} is already running")
        task = asyncio.create_task(coroutine, name=name)
        task.add_done_callback(self._log_failure)
        self._tasks[name] = task
        return task

    @staticmethod
    def _log_failure(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("Background task %s failed", task.get_name(), exc_info=exc)

    def snapshot(self) -> list[dict[str, Any]]:
        """Name and running state of every registered task, in start order."""
        return [{"name": name, "running": not task.done()} for name, task in self._tasks.items()]

    # ASYNC109 suggests asyncio.timeout() at the caller, but that would raise at the deadline
    # instead of naming each task still running, which is the point of this method.
    async def stop_all(self, timeout: float = 10) -> None:  # noqa: ASYNC109
        """Cancels every task and waits at most `timeout` seconds for them to finish.

        A task that is still running after that is logged and left behind, so one task that
        ignores cancellation cannot hold up the rest of the shutdown.
        """
        tasks, self._tasks = self._tasks, {}
        for task in tasks.values():
            task.cancel()
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks.values(), timeout=timeout)
        for name, task in tasks.items():
            if task in pending:
                logger.error("Background task %s did not stop within %g s", name, timeout)
