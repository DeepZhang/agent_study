"""记忆系统的明确业务错误；错误消息不包含记忆原文或凭据。"""


class MemoryError(Exception):
    pass


class MemoryNotFound(MemoryError):
    """不存在或不属于当前用户，统一返回相同错误。"""


class MemoryConflict(MemoryError):
    """重放内容不一致，或调用方持有的版本已经过期。"""


class SemanticUnavailable(MemoryError):
    """模型或向量服务不可用，关系数据库中的记录仍然有效。"""
