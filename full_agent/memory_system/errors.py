"""记忆系统的明确业务错误；错误消息不包含记忆原文或凭据。"""


class MemoryError(Exception):
    pass


class MemoryNotFound(MemoryError):
    """不存在或不属于当前用户，统一返回相同错误。"""


class MemoryConflict(MemoryError):
    """重放内容不一致，或调用方持有的版本已经过期。"""


from ..infrastructure.errors import SemanticUnavailable as InfrastructureSemanticUnavailable


class SemanticUnavailable(MemoryError, InfrastructureSemanticUnavailable):
    """保留记忆系统既有错误继承关系。"""
