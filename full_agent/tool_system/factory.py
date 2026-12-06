"""集中注册工具，并组装常用权限场景的执行器。"""

from pathlib import Path

from ..observability.service import EventSink
from .builtin.calculator import CALCULATOR_SPEC, calculate
from .builtin.fetch import FETCH_SPEC, FetchTool
from .builtin.files import READ_SPEC, WRITE_SPEC, FileTools
from .builtin.shell import SHELL_SPEC, ShellTool
from .builtin.web_search import WEB_SEARCH_SPEC, WebSearchTool
from .builtin.workspace import Workspace
from .executor import ToolExecutor
from .policy import ToolPolicy
from .registry import ToolRegistry


def create_tool_registry(
    workspace: str | Path | None = None,
    *,
    search_api_key: str = "",
) -> ToolRegistry:
    """创建独立注册表；配置由入口传入，不在工厂隐式读取配置或联网。"""
    scope = Workspace(Path(workspace) if workspace is not None else Path.cwd())
    files = FileTools(scope)
    registry = ToolRegistry()
    registry.register(CALCULATOR_SPEC, calculate)
    registry.register(READ_SPEC, files.read)
    registry.register(WRITE_SPEC, files.write)
    registry.register(FETCH_SPEC, FetchTool().fetch)
    registry.register(WEB_SEARCH_SPEC, WebSearchTool(api_key=search_api_key).search)
    registry.register(SHELL_SPEC, ShellTool(scope).execute)
    return registry


def create_executor(
    registry: ToolRegistry,
    *,
    allowed_permissions: frozenset[str],
    events: EventSink | None = None,
) -> ToolExecutor:
    """按显式指定的权限类别生成名称快照；更窄授权仍可直接使用 ToolPolicy。"""
    permissions = ToolPolicy(allowed_permissions=allowed_permissions).allowed_permissions
    allowed_names = frozenset(
        spec.name
        for spec in registry.list_specs()
        if spec.permission in permissions
    )

    return ToolExecutor(
        registry=registry,
        policy=ToolPolicy(
            allowed_tools=allowed_names,
            allowed_permissions=permissions,
        ),
        events=events,
    )


def create_readonly_executor(
    registry: ToolRegistry,
    *,
    events: EventSink | None = None,
) -> ToolExecutor:
    """授权创建时已注册的所有只读工具；后续注册不会扩大权限。"""
    return create_executor(registry, allowed_permissions=frozenset({"read_only"}), events=events)
