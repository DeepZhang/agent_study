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


def load_config(path: Path = CONFIG_PATH) -> ModelConfig:
    with path.open(encoding="utf-8") as config_file:
        data = json.load(config_file)
    if not isinstance(data, dict):
        raise ValueError("config.json 顶层必须是 JSON 对象")
    for name in ("model", "base_url", "key"):
        if not isinstance(data.get(name), str) or not data[name].strip():
            raise ValueError(f"config.json 缺少有效的字符串配置：{name}")
    return ModelConfig(**{name: data[name] for name in ("model", "base_url", "key")})
