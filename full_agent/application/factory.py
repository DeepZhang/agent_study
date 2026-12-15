"""组合根：集中配置和组装依赖，不新增执行循环。"""

from contextlib import ExitStack
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

from ..config import (CONFIG_PATH, ContextConfig, MemoryConfig, RagConfig, load_config,
                      load_context_config, load_memory_config, load_rag_config)
from ..context_system.factory import create_context_service
from ..memory_system.factory import create_memory_service
from ..memory_system.manager import identifier
from ..memory_system.policy import MemoryPolicy
from ..observability.store import JsonlEventStore
from ..planning_system.factory import create_planning_service
from ..rag_system.factory import create_rag_service
from ..rag_system.tool_adapter import register_rag_tools
from ..runtime.agent import AgentServices
from ..runtime.execution import ModelStepExecutor
from ..runtime.sqlite_store import SQLiteCheckpointStore
from ..skill_system.factory import create_skill_manager
from ..tool_system.builtin.calculator import CALCULATOR_SPEC, calculate
from ..tool_system.factory import create_readonly_executor
from ..tool_system.registry import ToolRegistry
from .learning import LearningContext, create_learning_verifier, learning_result_context
from .service import AgentApplication

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data/application"


def application_directory(data_dir, user_id, *, live=False):
    identifier(user_id)
    return Path(data_dir).resolve() / ("live" if live else "offline") / sha256(user_id.encode()).hexdigest()[:24]


def create_application(data_dir=DEFAULT_DATA_DIR, *, user_id="learner", live=False,
                       config_path=CONFIG_PATH, semantic=False, model=None, events=None):
    """默认脚本模型/关键词检索；live 读根配置，semantic 显式启用本地 BGE/Qdrant。"""
    if type(live) is not bool or type(semantic) is not bool:
        raise ValueError("live 与 semantic 必须为布尔值")
    directory = application_directory(data_dir, user_id, live=live)
    directory.mkdir(parents=True, exist_ok=True)
    resources = ExitStack()
    try:
        memory_config = load_memory_config(Path(config_path)) if live else MemoryConfig()
        rag_config = load_rag_config(Path(config_path)) if live else RagConfig()
        context_config = load_context_config(Path(config_path)) if live else ContextConfig()
        memory_config = replace(memory_config, database_path=directory / "memory.sqlite3",
            vector_path=directory / "memory_vectors", semantic_enabled=semantic)
        rag_config = replace(rag_config, database_path=directory / "rag.sqlite3",
            vector_path=directory / "rag_vectors", semantic_enabled=semantic)
        if model is None:
            if live:
                from ..llm.responses import ResponsesModelClient
                model = ResponsesModelClient(load_config(Path(config_path)))
                close_model = getattr(model.client, "close", None)
                if close_model is not None:
                    resources.callback(close_model)
            else:
                from .demo import LearningDemonstrationModel
                model = LearningDemonstrationModel()
        memory = resources.enter_context(create_memory_service(memory_config))
        rag = resources.enter_context(create_rag_service(rag_config, user_id=user_id, kb_id="learning"))
        store = SQLiteCheckpointStore(directory / "runtime.sqlite3")
        resources.callback(store.close)
        sink = events if events is not None else JsonlEventStore(directory / "events.jsonl")
        registry = ToolRegistry()
        registry.register(CALCULATOR_SPEC, calculate)
        register_rag_tools(registry, rag)
        tools = create_readonly_executor(registry, events=sink)
        skills = create_skill_manager(Path(__file__).resolve().parent / "skills")
        services = AgentServices(
            create_planning_service(model), ModelStepExecutor(model, tools, skills=skills,
                result_context_adapter=learning_result_context),
            create_learning_verifier(rag, memory, user_id), checkpoints=store,
            memory=memory, memory_policy=LearningContext(memory, policy=MemoryPolicy(max_query_chars=400)), events=sink,
            context=create_context_service(), context_config=context_config,
        )
        return AgentApplication(user_id=user_id, mode="live" if live else "offline", directory=directory,
            services=services, memory=memory, rag=rag, events=sink, close_resources=resources.close)
    except BaseException:
        resources.close()
        raise
