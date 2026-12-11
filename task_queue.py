import asyncio
import uuid
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Awaitable
from enum import Enum
import logging

from logging_setup import get_loggers, log_event

logger, events_logger = get_loggers()


class TaskStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    RETRYING = "retrying"


@dataclass
class Task:
    """Represents a background task."""
    id: str = field(default_factory=lambda: str(uuid.uuid4())[:8])
    name: str = ""
    coro_factory: Callable[[], Awaitable[Any]] = None
    priority: int = 0
    max_retries: int = 3
    retry_count: int = 0
    status: TaskStatus = TaskStatus.PENDING
    result: Any = None
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    user_id: Optional[int] = None
    metadata: Dict = field(default_factory=dict)

    def __lt__(self, other):
        return self.priority > other.priority  # Higher priority first


class FloodWaitError(Exception):
    """Raised when Telegram returns FloodWait."""
    def __init__(self, wait_seconds: int):
        self.wait_seconds = wait_seconds
        super().__init__(f"FloodWait: {wait_seconds}s")


class TaskQueue:
    """
    Async background task queue with:
    - Priority ordering
    - Concurrency limits (semaphore)
    - Automatic FloodWait retry with exponential backoff
    - Task tracking and status reporting
    """

    def __init__(
        self,
        max_concurrency: int = 3,
        default_max_retries: int = 3,
        base_backoff: float = 1.0,
        max_backoff: float = 60.0,
    ):
        self.queue: asyncio.PriorityQueue[Task] = asyncio.PriorityQueue()
        self.semaphore = asyncio.Semaphore(max_concurrency)
        self.max_concurrency = max_concurrency
        self.default_max_retries = default_max_retries
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff

        self.running_tasks: Dict[str, Task] = {}
        self.completed_tasks: Dict[str, Task] = {}
        self.worker_task: Optional[asyncio.Task] = None
        self._shutdown = False
        self._worker_started = False

    async def start(self):
        """Start the background worker."""
        if self._worker_started:
            return
        self._worker_started = True
        self._shutdown = False
        self.worker_task = asyncio.create_task(self._worker_loop())
        logger.info(f"TaskQueue worker started (max_concurrency={self.max_concurrency})")

    async def stop(self, wait: bool = True):
        """Stop the worker, optionally waiting for running tasks."""
        self._shutdown = True
        if self.worker_task:
            if wait:
                await self.worker_task
            else:
                self.worker_task.cancel()
                try:
                    await self.worker_task
                except asyncio.CancelledError:
                    pass
        logger.info("TaskQueue worker stopped")

    async def enqueue(
        self,
        name: str,
        coro_factory: Callable[[], Awaitable[Any]],
        priority: int = 0,
        max_retries: Optional[int] = None,
        user_id: Optional[int] = None,
        metadata: Optional[Dict] = None,
    ) -> Task:
        """Add a task to the queue."""
        task = Task(
            name=name,
            coro_factory=coro_factory,
            priority=priority,
            max_retries=max_retries or self.default_max_retries,
            user_id=user_id,
            metadata=metadata or {},
        )
        await self.queue.put(task)
        log_event(
            events_logger,
            action="task_enqueued",
            status="success",
            user_id=user_id,
            request_id=task.id,
            details={"task_name": name, "priority": priority},
        )
        logger.info(f"Enqueued task {task.id}: {name} (priority={priority})")
        return task

    async def _worker_loop(self):
        """Main worker loop processing tasks."""
        while not self._shutdown:
            try:
                # Wait for a task with timeout to check shutdown
                task = await asyncio.wait_for(self.queue.get(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

            if self._shutdown:
                await self.queue.put(task)
                break

            # Process task with concurrency limit
            await self._process_task(task)

    async def _process_task(self, task: Task):
        """Process a single task with retries and FloodWait handling."""
        async with self.semaphore:
            self.running_tasks[task.id] = task
            task.status = TaskStatus.RUNNING
            task.started_at = time.time()

            while task.retry_count <= task.max_retries:
                try:
                    log_event(
                        events_logger,
                        action="task_started",
                        status="running",
                        user_id=task.user_id,
                        request_id=task.id,
                        details={"task_name": task.name, "retry": task.retry_count},
                    )

                    result = await task.coro_factory()
                    task.result = result
                    task.status = TaskStatus.COMPLETED
                    task.completed_at = time.time()

                    log_event(
                        events_logger,
                        action="task_completed",
                        status="success",
                        user_id=task.user_id,
                        request_id=task.id,
                        duration_ms=(task.completed_at - task.started_at) * 1000,
                        details={"task_name": task.name},
                    )
                    logger.info(f"Task {task.id} ({task.name}) completed")
                    break

                except FloodWaitError as e:
                    task.retry_count += 1
                    task.status = TaskStatus.RETRYING

                    if task.retry_count > task.max_retries:
                        task.error = f"Max retries exceeded after FloodWait: {e.wait_seconds}s"
                        task.status = TaskStatus.FAILED
                        task.completed_at = time.time()
                        log_event(
                            events_logger,
                            action="task_failed",
                            status="floodwait_max_retries",
                            user_id=task.user_id,
                            request_id=task.id,
                            duration_ms=(task.completed_at - task.started_at) * 1000,
                            details={"task_name": task.name, "wait_seconds": e.wait_seconds},
                            level=logging.ERROR,
                        )
                        logger.error(f"Task {task.id} failed: {task.error}")
                        break

                    # Exponential backoff with jitter
                    wait_time = min(
                        self.base_backoff * (2 ** (task.retry_count - 1)) + e.wait_seconds,
                        self.max_backoff,
                    )
                    log_event(
                        events_logger,
                        action="task_retrying",
                        status="floodwait_retry",
                        user_id=task.user_id,
                        request_id=task.id,
                        details={
                            "task_name": task.name,
                            "retry": task.retry_count,
                            "wait_seconds": wait_time,
                        },
                        level=logging.WARNING,
                    )
                    logger.warning(f"Task {task.id} FloodWait: waiting {wait_time:.1f}s (retry {task.retry_count})")
                    await asyncio.sleep(wait_time)

                except Exception as e:
                    task.retry_count += 1
                    task.error = str(e)
                    task.status = TaskStatus.FAILED if task.retry_count > task.max_retries else TaskStatus.RETRYING

                    if task.retry_count > task.max_retries:
                        task.completed_at = time.time()
                        log_event(
                            events_logger,
                            action="task_failed",
                            status="error",
                            user_id=task.user_id,
                            request_id=task.id,
                            duration_ms=(task.completed_at - task.started_at) * 1000,
                            details={"task_name": task.name, "error": str(e)},
                            level=logging.ERROR,
                        )
                        logger.error(f"Task {task.id} failed after {task.retry_count} retries: {e}")
                        break

                    # Exponential backoff for generic errors
                    wait_time = min(
                        self.base_backoff * (2 ** (task.retry_count - 1)),
                        self.max_backoff,
                    )
                    log_event(
                        events_logger,
                        action="task_retrying",
                        status="error_retry",
                        user_id=task.user_id,
                        request_id=task.id,
                        details={"task_name": task.name, "retry": task.retry_count, "wait_seconds": wait_time},
                        level=logging.WARNING,
                    )
                    logger.warning(f"Task {task.id} error, retrying in {wait_time:.1f}s: {e}")
                    await asyncio.sleep(wait_time)

            # Move to completed
            self.running_tasks.pop(task.id, None)
            self.completed_tasks[task.id] = task

            # Limit completed tasks history
            if len(self.completed_tasks) > 1000:
                oldest = min(self.completed_tasks.keys(), key=lambda k: self.completed_tasks[k].completed_at or 0)
                self.completed_tasks.pop(oldest, None)

    def get_task_status(self, task_id: str) -> Optional[Task]:
        """Get task by ID."""
        if task_id in self.running_tasks:
            return self.running_tasks[task_id]
        return self.completed_tasks.get(task_id)

    def get_stats(self) -> Dict:
        """Get queue statistics."""
        return {
            "queued": self.queue.qsize(),
            "running": len(self.running_tasks),
            "completed": len(self.completed_tasks),
            "max_concurrency": self.max_concurrency,
            "active_tasks": [
                {
                    "id": t.id,
                    "name": t.name,
                    "status": t.status.value,
                    "user_id": t.user_id,
                    "duration_ms": (time.time() - t.started_at) * 1000 if t.started_at else 0,
                }
                for t in self.running_tasks.values()
            ],
        }


# Global queue instance
_queue: Optional[TaskQueue] = None


def get_queue() -> TaskQueue:
    """Get or create the global task queue."""
    global _queue
    if _queue is None:
        _queue = TaskQueue()
    return _queue


async def init_queue(max_concurrency: int = 3) -> TaskQueue:
    """Initialize and start the global queue."""
    global _queue
    _queue = TaskQueue(max_concurrency=max_concurrency)
    await _queue.start()
    return _queue


async def shutdown_queue():
    """Shutdown the global queue."""
    global _queue
    if _queue:
        await _queue.stop()
        _queue = None