from threading import RLock

from .models import AgentDescriptor


class AgentRegistry:
    """可信宿主登记描述符和工厂。每次调用 factory 都必须创建独立 Agent。"""

    def __init__(self):
        self._workers = {}
        self._lock = RLock()

    def register(self, descriptor: AgentDescriptor, factory):
        if not isinstance(descriptor, AgentDescriptor) or not callable(factory):
            raise ValueError("需要 AgentDescriptor 与 Agent factory")
        with self._lock:
            if descriptor.agent_id in self._workers:
                raise ValueError("Worker ID 已注册")
            self._workers[descriptor.agent_id] = (descriptor, factory)

    def descriptors(self):
        with self._lock:
            return [item[0] for item in self._workers.values()]

    def get(self, agent_id):
        with self._lock:
            return self._workers[agent_id]
