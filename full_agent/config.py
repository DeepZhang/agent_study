"""共用工程根目录配置，不在各系统中分别读取配置文件。"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path


CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"


@dataclass(frozen=True)
class ModelConfig:
    model: str
    base_url: str
    key: str = field(repr=False)


@dataclass(frozen=True)
class ToolConfig:
    workspace: Path
    web_search_api_key: str = field(default="", repr=False)


@dataclass(frozen=True)
class MemoryConfig:
    database_path: Path = CONFIG_PATH.parent / "full_agent/data/memory.sqlite3"
    vector_path: Path = CONFIG_PATH.parent / "full_agent/data/memory_vectors"
    model_cache_path: Path = CONFIG_PATH.parent / "full_agent/data/models"
    model_name: str = "BAAI/bge-small-zh-v1.5"
    model_revision: str = "7999e1d3359715c523056ef9478215996d62a620"
    dimension: int = 512
    query_instruction: str = "为这个句子生成表示以用于检索相关文章："
    semantic_enabled: bool = True

    def __post_init__(self) -> None:
        if type(self.semantic_enabled) is not bool or type(self.dimension) is not int or self.dimension <= 0:
            raise ValueError("记忆语义开关必须是布尔值，向量维度必须是正整数")
        for value in (self.model_name, self.model_revision):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("本地向量模型名称和版本不能为空")
        if re.fullmatch(r"[0-9a-f]{40}", self.model_revision) is None:
            raise ValueError("记忆向量模型版本必须固定为 40 位小写提交 SHA，不能使用浮动分支或标签")
        if not isinstance(self.query_instruction, str):
            raise ValueError("查询编码前缀必须是字符串")


def _load_data(path: Path) -> dict:
    with path.open(encoding="utf-8") as config_file:
        data = json.load(config_file)
    if not isinstance(data, dict):
        raise ValueError("config.json 顶层必须是 JSON 对象")
    return data


def load_config(path: Path = CONFIG_PATH) -> ModelConfig:
    data = _load_data(path)
    for name in ("model", "base_url", "key"):
        if not isinstance(data.get(name), str) or not data[name].strip():
            raise ValueError(f"config.json 缺少有效的字符串配置：{name}")
    return ModelConfig(**{name: data[name] for name in ("model", "base_url", "key")})


def load_tool_config(path: Path = CONFIG_PATH) -> ToolConfig:
    """只由入口显式调用；不改写配置，工具内部不读取文件或继承模型密钥。"""
    data = _load_data(path)
    tools = data.get("tools", {})
    if not isinstance(tools, dict):
        raise ValueError("tools 配置必须是 JSON 对象")
    workspace = tools.get("workspace", ".")
    if not isinstance(workspace, str) or not workspace.strip():
        raise ValueError("tools.workspace 必须是有效路径字符串")
    root = Path(workspace)
    if not root.is_absolute():
        root = path.resolve().parent / root
    search = tools.get("web_search", {})
    if not isinstance(search, dict) or search.get("provider", "tavily") != "tavily":
        raise ValueError("tools.web_search 必须是对象，当前仅支持 tavily provider")
    api_key = search.get("api_key", "")
    if not isinstance(api_key, str) or any(char in api_key for char in "\r\n\0"):
        raise ValueError("tools.web_search.api_key 必须是不含换行的字符串")
    return ToolConfig(workspace=root.resolve(), web_search_api_key=api_key)


def load_memory_config(path: Path = CONFIG_PATH) -> MemoryConfig:
    """可选 memory 配置；相对路径以配置文件目录为准，不读取或复用模型 API key。"""
    settings = _load_data(path).get("memory", {})
    if not isinstance(settings, dict):
        raise ValueError("memory 配置必须是对象")
    defaults = MemoryConfig()
    known = set(defaults.__dataclass_fields__)
    if settings.keys() - known:
        raise ValueError("memory 配置包含未知字段")
    values = {}
    for name in known:
        value = settings.get(name, getattr(defaults, name))
        if name.endswith("_path"):
            if not isinstance(value, (str, Path)) or not str(value).strip():
                raise ValueError("记忆存储路径必须是非空字符串")
            value = Path(value)
            if not value.is_absolute():
                value = path.resolve().parent / value
            value = value.resolve()
        values[name] = value
    return MemoryConfig(**values)
