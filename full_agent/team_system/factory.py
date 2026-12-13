from pathlib import Path

from .bus import SQLiteMessageBus
from .coordinator import TeamCoordinator
from .router import AgentRouter
from .store import SQLiteTeamStore
from .worker import WorkerRunner


def create_team_service(directory, registry, *, events=None):
    """关闭时调用 coordinator.store.close()；Worker 检查点连接按运行创建并关闭。"""
    directory = Path(directory)
    store = SQLiteTeamStore(directory / "team.sqlite3")
    bus = SQLiteMessageBus(store)
    router = AgentRouter(registry, bus)
    runner = WorkerRunner(registry, bus, directory / "workers.sqlite3", events=events)
    return TeamCoordinator(router, runner, events=events)
