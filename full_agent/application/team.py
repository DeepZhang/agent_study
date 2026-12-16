"""多 Agent 应用组装：研究 Worker -> 计划 Worker，复用既有 Router/Bus/Runtime。"""

from dataclasses import replace
import json
from pathlib import Path
from uuid import uuid4

from ..config import CONFIG_PATH, load_config
from ..planning_system.models import TaskSpec
from ..runtime.agent import Agent
from ..runtime.models import RunLimits
from ..skill_system.factory import create_skill_manager
from ..team_system.factory import create_team_service
from ..team_system.models import AgentDescriptor, AgentTask, TeamPolicy, identifier
from ..team_system.registry import AgentRegistry
from .factory import DEFAULT_DATA_DIR, create_application
from .learning import DEFAULT_QUESTION, create_learning_task, task_contract
from .team_learning import RESEARCH_SCHEMA, create_research_verifier, create_team_plan_verifier


class TeamApplication:
    """本地可信单用户应用门面；固定团队 DAG，Worker 内部仍由模型规划执行。"""

    def __init__(self, host, coordinator):
        self.host, self.coordinator = host, coordinator
        self.user_id, self.directory = host.user_id, host.directory
        self._closed = False

    def _team(self, team_id):
        self.host._ensure_open()
        team = self.coordinator.store.team(team_id)
        if team["user_id"] != self.user_id:
            raise KeyError("团队不存在或不可访问")
        return team

    def submit(self, question=DEFAULT_QUESTION, *, session_id=None, policy=None, limits=None):
        self.host._ensure_open(execution=True)
        session_id = session_id or str(uuid4())
        identifier(session_id)
        limits = limits if limits is not None else RunLimits(max_model_calls=24, max_tool_calls=24, max_seconds=360)
        policy = policy if policy is not None else TeamPolicy()
        if not isinstance(limits, RunLimits) or not isinstance(policy, TeamPolicy):
            raise TypeError("团队执行须提供 RunLimits 和 TeamPolicy")
        policy = replace(policy,
            max_model_calls=min(policy.max_model_calls, max(1, limits.max_model_calls)),
            max_tool_calls=min(policy.max_tool_calls, max(1, limits.max_tool_calls)),
            max_seconds=min(policy.max_seconds, limits.max_seconds))
        profile = self.host._profile()
        base_task = create_learning_task(question, profile, limits, self.host.mode)
        task = TaskSpec(base_task.goal, base_task.acceptance_checks, base_task.constraints + (
            "团队计划使用一个最终步骤；通过 read_team_artifact 读取研究产物，使用 calculate 核对每日时间。",
            "本任务无直接 RAG 工具；每次修复须重新读取研究产物和运行计算器，保持本次实际工具证据。",
        ))
        research = TaskSpec(
            f"用户请求：{question}\n检索 Agent 学习知识库，为后续三天学习计划提供至少三条不同且有效的原文证据。",
            ("team_research_complete",),
            ("研究任务使用一个最终步骤；每条证据须完整复制实际工具结果的 content、section、chunk_id、version_id。",
             "最终 JSON 总长度不超过 5500 字符。资料不足时等待用户；不得缩写 content 或编造资料。",
             "研究产物 schema：" + json.dumps(RESEARCH_SCHEMA, ensure_ascii=False)),
        )
        research_limits = replace(limits,
            max_model_calls=limits.max_model_calls // 2,
            max_tool_calls=limits.max_tool_calls // 2)
        planner_limits = replace(limits,
            max_model_calls=limits.max_model_calls - research_limits.max_model_calls,
            max_tool_calls=limits.max_tool_calls - research_limits.max_tool_calls)
        tasks = [
            AgentTask("research", research, "research", {"knowledge_research"},
                      allowed_tools={"search_knowledge", "get_knowledge_chunk"}, limits=research_limits),
            AgentTask("plan", task, "planner", {"learning_plan"},
                      allowed_tools={"calculate"}, depends_on=("research",), limits=planner_limits),
        ]
        team_id = self.coordinator.submit(tasks, user_id=self.user_id, session_id=session_id, policy=policy)
        self.host.memory.open_session(self.user_id, session_id)
        self.host.memory.append_message(self.user_id, session_id,
            {"role": "user", "type": "team_application_input", "team_id": team_id, "content": question},
            message_id=f"team:{team_id}:user")
        return team_id

    def status(self, team_id):
        self._team(team_id)
        return team_status(self.coordinator.store, team_id, self.user_id)

    def resume(self, team_id):
        self.host._ensure_open(execution=True)
        team = self._team(team_id)
        tasks = [AgentTask.from_dict(item) for item in json.loads(team["manifest"])]
        contract = task_contract(next(task.task for task in tasks if task.task_id == "plan"))
        if contract["mode"] != self.host.mode:
            raise ValueError("团队模式与当前应用不匹配")
        if team["status"] == "running":
            profile = self.host.memory.get(self.user_id, contract["profile_ref"]["memory_id"])
            if not profile.active or profile.version_id != contract["profile_ref"]["version_id"]:
                raise ValueError("学习档案已经变更，请重新提交团队任务")
            self.coordinator.resume(team_id)
        snapshot = self.status(team_id)
        if snapshot["answer"] is not None:
            self.host.memory.append_message(self.user_id, team["session_id"],
                {"role": "assistant", "type": "team_application_output", "team_id": team_id,
                 "content": json.dumps(snapshot["answer"], ensure_ascii=False)},
                message_id=f"team:{team_id}:assistant")
        return snapshot

    def run(self, question=DEFAULT_QUESTION, **kwargs):
        return self.resume(self.submit(question, **kwargs))

    def cancel(self, team_id):
        self._team(team_id)
        self.coordinator.cancel(team_id)

    def close(self):
        if not self._closed:
            self.coordinator.store.close()
            self.host.close()
            self._closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def team_status(store, team_id, user_id):
    team = store.team(team_id)
    if team["user_id"] != user_id:
        raise KeyError("团队不存在或不可访问")
    snapshot = {"team_id": team_id, "status": team["status"], "deadline": team["deadline"],
        "tasks": [{"task_id": row["task_id"], "status": row["status"], "agent_id": row["agent_id"],
                   "run_id": row["run_id"], "result": json.loads(row["result"]) if row["result"] else None}
                  for row in store.tasks(team_id)], "answer": None}
    final = next((task for task in snapshot["tasks"] if task["task_id"] == "plan"), None)
    if snapshot["status"] == "completed" and final and final["result"]:
        reference = final["result"]["artifact"]
        artifact = store.artifact(team_id, reference["artifact_id"])
        if artifact["sha256"] != reference["sha256"]:
            raise ValueError("最终产物摘要不一致")
        snapshot["answer"] = json.loads(artifact["content"])
    return snapshot


def create_team_application(data_dir=DEFAULT_DATA_DIR, *, user_id="learner", live=False,
                            config_path=CONFIG_PATH, model_factory=None, events=None, semantic=False):
    """每次投递在执行线程内创建独立资源。当前团队应用只用关键词检索，避免共享本地向量目录。"""
    if semantic:
        raise ValueError("团队应用暂使用关键词检索；Qdrant 本地目录不能由独立 Worker 同时持有")
    identifier(user_id)
    if live:
        # 在创建 Team 数据库之前校验配置，避免无效配置留下半初始化目录。
        load_config(Path(config_path))
    # 宿主只维护档案、知识库、状态；模型客户端仅在 Worker 实际执行时创建。
    from .demo import LearningDemonstrationModel
    host = create_application(data_dir, user_id=user_id, live=live, config_path=config_path, events=events,
                              model=LearningDemonstrationModel())
    registry = AgentRegistry()
    for role, capability, tool_names in (
        ("research", "knowledge_research", {"search_knowledge", "get_knowledge_chunk"}),
        ("planner", "learning_plan", {"calculate"}),
    ):
        def factory(role=role):
            from .team_demo import TeamLearningDemonstrationModel
            model = model_factory(role) if model_factory else (None if live else TeamLearningDemonstrationModel(role))
            app = create_application(data_dir, user_id=user_id, live=live, config_path=config_path,
                                     model=model, events=host.events)
            try:
                if role == "research":
                    app.services.memory_policy = None
                    app.services.execution.skills = None
                    app.services.verification = create_research_verifier(app.rag)
                else:
                    app.services.execution.skills = create_skill_manager(
                        Path(__file__).resolve().parent / "team_skills")
                    app.services.verification = create_team_plan_verifier(app.rag, app.memory, user_id)
                agent = Agent(app.services)
                agent.close_resources = app.close
                return agent
            except BaseException:
                app.close()
                raise
        registry.register(AgentDescriptor(role + "-worker", role, {capability}, tool_names=tool_names), factory)
    try:
        coordinator = create_team_service(host.directory / "team", registry, events=host.events)
        return TeamApplication(host, coordinator)
    except BaseException:
        host.close()
        raise
