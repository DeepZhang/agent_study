"""统一 CLI；注册参数只使用标准库，保持原骨架入口无需额外依赖。"""

import argparse
import json
from pathlib import Path

from ..config import CONFIG_PATH

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data/application"


def add_commands(parser):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    common.add_argument("--user-id", default="learner")
    common.add_argument("--config", type=Path, default=CONFIG_PATH)
    common.add_argument("--live", action="store_true", help="使用真实 Responses 配置；数据与离线模式隔离")
    common.add_argument("--semantic", action="store_true", help="启用本地 BGE/Qdrant，需预先准备模型")
    commands = parser.add_subparsers(dest="command")
    for name, help_text in (("demo", "显式初始化示例资料和档案，运行完整单 Agent 场景"),
                            ("run", "运行学习计划任务，默认离线脚本模型，--live 使用真实模型"),
                            ("resume", "恢复已提交任务")):
        command = commands.add_parser(name, parents=[common], help=help_text)
        command.add_argument("--trace", action="store_true", help="显示模型、工具、上下文与验收事件")
        if name == "resume":
            command.add_argument("run_id")
        else:
            command.add_argument("--session-id")
            command.add_argument("--question")
            command.add_argument("--max-model-calls", type=int, default=20)
            command.add_argument("--max-tool-calls", type=int, default=15)
            command.add_argument("--max-seconds", type=float, default=300)
            command.add_argument("--submit-only", action="store_true", help="仅保存任务，稍后 resume")
    profile = commands.add_parser("profile", parents=[common], help="显式保存当前用户确认的学习档案")
    profile.add_argument("--completed-topic", action="append", default=[])
    profile.add_argument("--daily-minutes", type=int, default=60)
    ingest = commands.add_parser("ingest", parents=[common], help="将本地资料发布到当前用户知识库")
    ingest.add_argument("paths", type=Path, nargs="+")
    for name in ("status", "cancel"):
        command = commands.add_parser(name, parents=[common], help="查看状态" if name == "status" else "请求协作取消")
        command.add_argument("run_id")


def _summary(state):
    answer = state.final_answer
    if answer:
        try:
            answer = json.loads(answer)
        except ValueError:
            pass
    return {"run_id": state.context.run_id, "session_id": state.context.session_id,
            "status": state.status.value, "stop_reason": state.stop_reason,
            "counts": {"model": state.model_call_count, "tool": state.tool_call_count,
                       "fix": state.fix_count, "replan": state.replan_count}, "answer": answer}


def execute(args):
    # 重依赖在用户选择实际应用命令后才导入。
    from ..runtime.agent import TERMINAL
    from ..runtime.models import RunLimits, RunStatus
    from ..runtime.sqlite_store import SQLiteCheckpointStore
    from .factory import application_directory, create_application
    from .learning import DEFAULT_QUESTION, LearningProfile

    try:
        if args.command in ("status", "cancel"):
            path = application_directory(args.data_dir, args.user_id, live=args.live) / "runtime.sqlite3"
            if not path.is_file():
                raise KeyError("没有任务数据库")
            # 不创建模型、向量索引或知识库连接，运行期间也可从另一个进程取消。
            store = SQLiteCheckpointStore(path)
            try:
                state = store.load(args.run_id)
                if state.context.user_id != args.user_id:
                    raise KeyError("不可访问")
                if args.command == "cancel":
                    if state.status not in TERMINAL:
                        store.request_cancel(args.run_id, "user_cancelled")
                    print(json.dumps({"run_id": args.run_id, "cancel_requested": state.status not in TERMINAL},
                                     ensure_ascii=False))
                else:
                    print(json.dumps(_summary(state), ensure_ascii=False, indent=2))
            finally:
                store.close()
            return 0
        data_dir = args.data_dir / "demo" if args.command == "demo" else args.data_dir
        print("真实 Responses API 模式" if args.live else "离线教学模式：脚本模型；记忆、RAG、工具和验收实际执行。")
        with create_application(data_dir, user_id=args.user_id, live=args.live,
                                config_path=args.config, semantic=args.semantic) as app:
            print("应用数据目录：", app.directory)
            if args.command == "profile":
                record = app.remember_profile(LearningProfile(tuple(args.completed_topic), args.daily_minutes))
                print(json.dumps({"memory_id": record.memory_id, "version_id": record.version_id,
                                  "profile": record.value}, ensure_ascii=False, indent=2))
                return 0
            if args.command == "ingest":
                from dataclasses import asdict
                reports = [app.ingest(path) for path in args.paths]
                print(json.dumps([asdict(report) for report in reports], ensure_ascii=False, indent=2))
                return 0 if all(report.status == "published" for report in reports) else 2
            if args.command == "resume":
                state = app.resume(args.run_id)
            else:
                if args.command == "demo":
                    from .demo import seed_demo
                    seed_demo(app)
                    print("示例资料为工程自带教学文本；首次初始化示例档案：已学工具调用，每天 60 分钟。")
                limits = RunLimits(max_model_calls=args.max_model_calls,
                                   max_tool_calls=args.max_tool_calls, max_seconds=args.max_seconds)
                state = app.submit(args.question or DEFAULT_QUESTION, session_id=args.session_id, limits=limits)
                print("任务已保存，run_id：", state.context.run_id, flush=True)
                if not args.submit_only:
                    state = app.resume(state.context.run_id)
            if args.trace:
                for event in app.events.query(run_id=state.context.run_id):
                    metadata = {key: event.payload[key] for key in
                                ("step_id", "tool_name", "phase", "passed", "selected_count", "excluded_count")
                                if key in event.payload}
                    print("TRACE", event.name, json.dumps(metadata, ensure_ascii=False))
            print(json.dumps(_summary(state), ensure_ascii=False, indent=2))
            return 0 if state.status in (RunStatus.CREATED, RunStatus.COMPLETED) else 2
    except KeyError:
        print("任务不存在或不可访问；请核对 --data-dir、--user-id 和 --live。")
        return 2
    except ValueError as error:
        print("操作未完成：", str(error))
        return 2
    except (OSError, RuntimeError) as error:
        print("操作未完成：", type(error).__name__, "；请检查数据路径、索引配置或服务状态。")
        return 2
