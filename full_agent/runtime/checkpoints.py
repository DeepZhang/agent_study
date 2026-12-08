"""进程内快照，便于检查阶段状态；不提供跨进程恢复或副作用的恰好一次执行。"""

from copy import deepcopy


class InMemoryCheckpointStore:
    def __init__(self):
        self._states = {}

    def save(self, state) -> None:
        self._states[state.context.run_id] = deepcopy(state)

    def load(self, run_id):
        return deepcopy(self._states[run_id])
