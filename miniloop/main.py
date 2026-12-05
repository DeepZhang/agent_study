import json
from pathlib import Path

from openai import OpenAI


CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.json"


def load_config() -> dict[str, str]:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(
            f"找不到配置文件：{CONFIG_PATH}\n"
            "请在工程根目录创建 config.json，并填写 model、base_url 和 key。"
        )

    with CONFIG_PATH.open(encoding="utf-8") as config_file:
        config = json.load(config_file)

    required_fields = ("model", "base_url", "key")
    missing_fields = [field for field in required_fields if not config.get(field)]
    if missing_fields:
        raise ValueError(f"配置文件缺少必填项：{', '.join(missing_fields)}")

    return config


def main() -> None:
    config = load_config()
    client = OpenAI(api_key=config["key"], base_url=config["base_url"])

    print("输入内容后回车发送，输入 exit 或 quit 结束。")
    while True:
        prompt = input("You: ").strip()
        if prompt.lower() in {"exit", "quit"}:
            break
        if not prompt:
            continue

        response = client.responses.create(
            model=config["model"],
            input=prompt,
        )
        print(f"Assistant: {response.output_text}\n")


if __name__ == "__main__":
    main()
