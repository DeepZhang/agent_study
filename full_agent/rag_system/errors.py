class RagError(Exception):
    """可向调用方报告的 RAG 错误。"""


class EvidenceNotFound(RagError):
    """不存在、已失效、或不属于当前知识库，统一返回此错误。"""
