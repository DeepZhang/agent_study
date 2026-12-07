"""记忆生命周期演示；默认仅 SQLite，--semantic 使用真实本地模型及 Qdrant。"""

import argparse
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..config import MemoryConfig, load_memory_config
from ..core.models import SourceRef
from .embedding import LocalEmbeddingClient
from .factory import create_memory_service
from .models import MemoryRecord


def demo(config: MemoryConfig) -> None:
    user, session, run = "demo-user-" + str(uuid4()), str(uuid4()), str(uuid4())
    with create_memory_service(config) as memory:
        memory.open_session(user, session)
        memory.start_run(user, session, run)
        message = memory.append_message(user, session, {"role": "user", "content": "记住：每天可以学习一小时。"}, run_id=run)
        working = memory.read_working(user, run)
        working.facts["topic"] = "Agent 工程"
        memory.save_working(user, working)
        first = memory.remember(MemoryRecord(user, "用户每天可以安排一小时学习。", "preference",
            SourceRef(message.message_id, "conversation_message"), fact_key="learning.daily_minutes", value={"minutes": 60}))
        print("首次保存：", first.memory_id, "版本", first.version)
        print("索引同步：", memory.process_index_jobs())
        result = memory.recall_details(user, "规划课程时我在时间方面有哪些限制？")
        print("召回方式：", result.mode, "提示：", result.warnings)
        print("召回内容：", [record.content for record in result.records])
        update = memory.append_message(user, session, {"role": "user", "content": "以后每天能学两小时。"}, run_id=run)
        current = memory.remember(replace(first, content="用户每天可以安排两小时学习。", value={"minutes": 120},
            source=SourceRef(update.message_id, "conversation_message")), expected_version_id=first.version_id)
        print("明确修正：", current.memory_id, "版本", current.version)
        print("索引同步：", memory.process_index_jobs())
    with create_memory_service(config) as memory:
        record = memory.recall(user, "", fact_key="learning.daily_minutes")[0]
        print("重新打开后：", record.content)
        memory.forget(user, record.memory_id)
        assert not memory.recall(user, "", fact_key="learning.daily_minutes")
        print("遗忘后召回：", memory.recall(user, "学习"))
        print("清理索引：", memory.process_index_jobs())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--semantic", action="store_true", help="用真实本地模型和 Qdrant 演示；模型需先准备")
    parser.add_argument("--prepare-model", action="store_true", help="明确允许下载固定版本的公开模型到本地缓存")
    parser.add_argument("--config", type=Path, help="显式读取配置文件的 memory 字段")
    parser.add_argument("--data-dir", type=Path, help="演示数据库和向量目录；默认使用临时目录")
    args = parser.parse_args()
    config = load_memory_config(args.config) if args.config else MemoryConfig()
    if args.prepare_model:
        LocalEmbeddingClient(config).prepare(allow_download=True)
        print("本地模型准备完成：", config.model_name, config.model_revision)
        if not args.semantic:
            return
    config = replace(config, semantic_enabled=args.semantic)
    if args.semantic:
        # 演示需完整验证语义链路；依赖/缓存缺失时直接报错，而不冒充成功。
        LocalEmbeddingClient(config).prepare()
    if args.data_dir:
        root = args.data_dir.resolve()
        demo(replace(config, database_path=root / "memory.sqlite3", vector_path=root / "vectors"))
    else:
        with TemporaryDirectory(prefix="agent-memory-demo-") as directory:
            root = Path(directory)
            demo(replace(config, database_path=root / "memory.sqlite3", vector_path=root / "vectors"))


if __name__ == "__main__":
    main()
