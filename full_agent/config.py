"""共用工程根目录配置，不在各系统中分别读取配置文件。"""

import json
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
