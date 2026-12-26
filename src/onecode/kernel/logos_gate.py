from concurrent.futures import Future, wait
import queue
import threading
from typing import Any, Callable

from onecode.kernel.action_intent import ActionIntent, ActionType
from onecode.kernel.action_mutation import ActionMutationScope
from onecode.kernel.context import OneCodeContext
from onecode.kernel.path_guard import PathGuard, PathGuardError
from onecode.kernel.permission_matrix import Decision, PermissionDecision, PermissionMatrix


class _DaemonThreadPoolExecutor:
    """Minimal daemon-worker executor so timed-out calls never block interpreter exit."""

    def __init__(self, max_workers: int = 1) -> None:
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers <= 0:
            raise ValueError("max_workers must be greater than zero")
        self._max_workers = max_workers
        self._shutdown = False
        self._lock = threading.Lock()
        self._queue: queue.SimpleQueue[tuple[Future[Any], Callable[[], Any]] | None] = queue.SimpleQueue()
        self._threads: list[threading.Thread] = []

    def _spawn_if_needed(self) -> None:
        if len(self._threads) >= self._max_workers:
            return
        thread = threading.Thread(
            target=self._worker_loop,
            name=f"onecode-gate-{len(self._threads)}",
            daemon=True,
        )
        thread.start()
        self._threads.append(thread)

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            future, fn = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = fn()
            except BaseException as exc:  # noqa: BLE001
                future.set_exception(exc)
            else:
                future.set_result(result)

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        with self._lock:
            if self._shutdown:
                raise RuntimeError("cannot schedule new futures after shutdown")
            future: Future[Any] = Future()
            self._queue.put((future, lambda: fn(*args, **kwargs)))
            self._spawn_if_needed()
            return future

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        with self._lock:
            self._shutdown = True
            pending_items: list[tuple[Future[Any], Callable[[], Any]] | None] = []
            if cancel_futures:
                while True:
                    try:
                        item = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if item is not None:
                        item[0].cancel()
                        pending_items.append(item)
                del pending_items
            worker_count = len(self._threads)
            for _ in range(worker_count):
                self._queue.put(None)
            threads = list(self._threads)
        if wait:
            for thread in threads:
                thread.join()


ThreadPoolExecutor = _DaemonThreadPoolExecutor


class LogosGate:
    def __init__(
        self,
        http_timeout_seconds: float = 60,
        permission_matrix: PermissionMatrix | None = None,
        executor_pool_size: int = 1,
    ) -> None:
        if isinstance(http_timeout_seconds, bool) or not isinstance(http_timeout_seconds, (int, float)) or http_timeout_seconds <= 0:
            raise ValueError("http_timeout_seconds must be greater than zero")
        if isinstance(executor_pool_size, bool) or not isinstance(executor_pool_size, int) or executor_pool_size <= 0:
            raise ValueError("executor_pool_size must be greater than zero")
        self.http_timeout_seconds = http_timeout_seconds
        self.permission_matrix = permission_matrix or PermissionMatrix()
        self.executor_pool_size = executor_pool_size
        self._executor: Any = None

    def __enter__(self) -> "LogosGate":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=True, cancel_futures=True)
            self._executor = None

    def reset_executor(self, *, wait: bool = False) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=wait, cancel_futures=True)
            self._executor = None

    def executor(self) -> Any:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=self.executor_pool_size)
        return self._executor

    def pool_polarity(self, busy_count: int = 0) -> dict[str, float | int | str]:
        busy = min(max(busy_count, 0), self.executor_pool_size)
        idle = self.executor_pool_size - busy
        delta_phi = (busy - idle) / self.executor_pool_size
        if delta_phi > 1 / 3:
            flow_control = "throttle"
        elif delta_phi < -1 / 3:
            flow_control = "activate"
        else:
            flow_control = "stable"
        return {
            "capacity": self.executor_pool_size,
            "busy": busy,
            "idle": idle,
            "delta_phi": delta_phi,
            "flow_control": flow_control,
        }

    def next_executor_slot(self, occupancy: list[int]) -> int | None:
        for index, busy in enumerate(occupancy[: self.executor_pool_size]):
            if busy == 0:
                return index
        return None

    def preflight(self, context: OneCodeContext, intent: ActionIntent) -> PermissionDecision:
        matrix_decision = self.permission_matrix.evaluate(context.state, intent)
        if matrix_decision.decision != Decision.ALLOWED:
            return matrix_decision

        if intent.action_type in {ActionType.WRITE_TEXT, ActionType.PATCH_TEXT}:
            try:
                PathGuard.resolve_target(context.workspace_root, intent.payload["path"])
            except PathGuardError:
                return PermissionDecision(
                    decision=Decision.HALTED,
                    reason="sovereignty_breach",
                    intent_type=intent.action_type.value,
                    state=str(context.state),
                    evidence_required=[],
                )

        return matrix_decision

    def run_bounded_action(self, action: Callable[[], dict[str, Any] | None]) -> dict[str, Any]:
        scope = ActionMutationScope()

        def managed_action() -> dict[str, Any] | None:
            with scope.activate():
                return action()

        future = self.executor().submit(managed_action)
        done, _ = wait([future], timeout=self.http_timeout_seconds)
        if not done:
            # Future.cancel cannot stop a running thread. Revoke guarded
            # filesystem commits before reporting timeout or reusing the gate.
            scope.revoke()
            future.cancel()
            self.reset_executor(wait=False)
            return {
                "status": "halted",
                "partial": True,
                "reason": "http_timeout",
                "payload": {},
            }
        try:
            payload = future.result()
        except Exception as exc:
            future.cancel()
            return {
                "status": "halted",
                "partial": True,
                "reason": "action_exception",
                "payload": {
                    "error_type": type(exc).__name__,
                    "error_message_tail": str(exc)[-1024:],
                },
            }

        return {
            "status": "completed",
            "partial": False,
            "reason": None,
            "payload": payload or {},
        }
