"""开发者配置错误抛异常；调用失败转换成 ToolResult。"""


class ToolDefinitionError(ValueError):
    """工具定义错误，必须在注册阶段修正。"""


class ToolFailure(Exception):
    """工具可以主动抛出的已知业务错误；message 会交回模型。"""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
