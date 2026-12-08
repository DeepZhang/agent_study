"""可选 OpenAI Responses API 适配；只有显式创建时才读取传入的模型配置。"""

from .client import ModelResponse


class ResponsesModelClient:
    def __init__(self, config, *, sdk_client=None):
        if sdk_client is None:
            from openai import OpenAI
            sdk_client = OpenAI(api_key=config.key, base_url=config.base_url, timeout=60, max_retries=0)
        self.client, self.model = sdk_client, config.model

    def respond(self, request):
        payload = dict(request)
        payload.setdefault("model", self.model)
        payload.setdefault("max_output_tokens", 4096)
        response = self.client.responses.create(**payload)
        return ModelResponse(
            status=response.status,
            output=[item.model_dump(mode="json") for item in response.output],
            text=response.output_text,
            usage=response.usage.model_dump(mode="json") if response.usage else {},
        )
