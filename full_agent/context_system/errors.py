class ContextError(ValueError):
    """请求结构或选择策略无效。"""


class ContextOverflow(ContextError):
    """必需信息超出预算；不截断任务或当前工具交互。"""

    def __init__(self, required_tokens: int, input_limit: int):
        self.required_tokens, self.input_limit = required_tokens, input_limit
        super().__init__(f"必需上下文需要约 {required_tokens} token，输入预算为 {input_limit}")
