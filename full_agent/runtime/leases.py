"""可续租的执行租约；心跳失败后阻止后续持久化和副作用。"""

from threading import Event, Thread
from typing import Protocol


class RuntimeLeaseUnavailable(RuntimeError):
    pass


class RuntimeLeaseLost(RuntimeError):
    pass


class LeaseStore(Protocol):
    def acquire_lease(self, run_id: str, *, ttl_seconds: float) -> str | None: ...

    def renew_lease(self, run_id: str, owner_id: str, *, ttl_seconds: float) -> bool: ...

    def release_lease(self, run_id: str, owner_id: str) -> None: ...


class NullLeaseGuard:
    owner_id: str | None = None

    def ensure(self) -> None:
        return None

    def close(self) -> None:
        return None


class LeaseGuard:
    """短任务也检查所有权；后台心跳让长模型/工具调用能够持续续租。"""

    def __init__(self, store: LeaseStore, run_id: str, ttl_seconds: float = 60):
        if not isinstance(run_id, str) or not run_id or ttl_seconds <= 0:
            raise ValueError("执行租约参数无效")
        self.store, self.run_id, self.ttl_seconds = store, run_id, ttl_seconds
        owner = store.acquire_lease(run_id, ttl_seconds=ttl_seconds)
        if owner is None:
            raise RuntimeLeaseUnavailable("runtime_run_leased")
        self.owner_id = owner
        self._lost = Event()
        self._stopped = Event()
        self._thread = Thread(target=self._heartbeat, name=f"runtime-lease-{run_id}", daemon=True)
        self._thread.start()

    def _heartbeat(self) -> None:
        interval = max(0.1, self.ttl_seconds / 3)
        while not self._stopped.wait(interval):
            try:
                renewed = self.store.renew_lease(
                    self.run_id, self.owner_id, ttl_seconds=self.ttl_seconds
                )
            except Exception:
                renewed = False
            if not renewed:
                self._lost.set()
                return

    def ensure(self) -> None:
        if self._lost.is_set():
            raise RuntimeLeaseLost("runtime_lease_lost")

    def close(self) -> None:
        self._stopped.set()
        self._thread.join(timeout=max(0.2, self.ttl_seconds / 3 + 0.1))
        try:
            self.store.release_lease(self.run_id, self.owner_id)
        except Exception:
            # 租约会自然过期；清理异常不应覆盖任务的真实终态。
            pass
