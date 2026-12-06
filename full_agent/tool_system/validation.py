"""JSON Schema 校验，不对模型传入的参数进行隐式类型转换。"""

import inspect
import json
import re
from typing import Any, Callable

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from .errors import ToolDefinitionError, ToolFailure
from .models import ToolSpec


PERMISSIONS = frozenset({"read_only", "write", "destructive"})


def validate_definition(spec: ToolSpec, handler: Callable[..., object]) -> None:
    if not isinstance(spec.name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", spec.name):
        raise ToolDefinitionError("工具名称只能包含字母、数字、下划线或连字符，长度 1～64")
    if not isinstance(spec.description, str) or not spec.description.strip():
        raise ToolDefinitionError("工具描述不能为空")
    if spec.permission not in PERMISSIONS:
        raise ToolDefinitionError(f"未知权限类别：{spec.permission}")
    if type(spec.idempotent) is not bool:
        raise ToolDefinitionError("idempotent 必须是布尔值")
    if spec.timeout_seconds is not None:
        raise ToolDefinitionError("同步执行器不支持强制超时，请使用 None；外部 I/O 在工具内部设置超时")
    if not callable(handler) or inspect.iscoroutinefunction(handler):
        raise ToolDefinitionError("handler 必须是同步可调用对象")

    schema = spec.parameters
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ToolDefinitionError("工具参数 Schema 顶层必须声明 type=object")
    try:
        json.dumps(schema, allow_nan=False)
        Draft202012Validator.check_schema(schema)
    except (SchemaError, TypeError, ValueError, RecursionError) as error:
        raise ToolDefinitionError("工具参数 Schema 无效或无法序列化") from error
    # Schema 必须自包含，禁止运行时隐式访问远程引用或本地文件。
    def check_refs(value: Any) -> None:
        if isinstance(value, dict):
            if "$ref" in value or "$dynamicRef" in value:
                raise ToolDefinitionError("第一版仅支持展开的自包含 Schema，不支持引用")
            for child in value.values():
                check_refs(child)
        elif isinstance(value, list):
            for child in value:
                check_refs(child)

    check_refs(schema)
    if schema.get("additionalProperties") is not False:
        raise ToolDefinitionError("参数 Schema 顶层必须设置 additionalProperties=false")
    properties = schema.get("properties", {})
    required = set(schema.get("required", []))
    if not required <= properties.keys():
        raise ToolDefinitionError("required 包含未定义的参数")
    try:
        signature = inspect.signature(handler)
        signature.bind(**{name: None for name in properties})
    except (ValueError, TypeError) as error:
        raise ToolDefinitionError("handler 签名与参数 Schema 不匹配") from error
    for parameter in signature.parameters.values():
        if (parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD,
                              parameter.KEYWORD_ONLY)
                and parameter.default is parameter.empty
                and parameter.name not in required):
            raise ToolDefinitionError(f"handler 必填参数必须在 Schema 中设为 required：{parameter.name}")


def parse_arguments(raw: str, schema: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    if not isinstance(raw, str):
        raise ToolFailure("INVALID_ARGUMENTS", "arguments 必须是 JSON 字符串")
    try:
        if len(raw.encode("utf-8")) > max_bytes:
            raise ToolFailure("ARGUMENTS_TOO_LARGE", "工具参数超过长度限制")
    except UnicodeError as error:
        raise ToolFailure("INVALID_ARGUMENTS", "工具参数包含无效字符") from error

    def reject_constant(value: str) -> None:
        raise ValueError("不允许非有限数字")

    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("不允许重复的 JSON 字段")
            result[key] = value
        return result

    try:
        arguments = json.loads(raw, parse_constant=reject_constant, object_pairs_hook=unique_object)
        # 1e999 等有效 JSON 数字在 Python 中会溢出为 inf，仍须拒绝。
        json.dumps(arguments, allow_nan=False)
    except (ValueError, TypeError, RecursionError, OverflowError) as error:
        raise ToolFailure("INVALID_ARGUMENTS", "参数不是有效的有限 JSON，或包含重复字段、嵌套过深") from error
    if not isinstance(arguments, dict):
        raise ToolFailure("INVALID_ARGUMENTS", "参数顶层必须是 JSON 对象")
    error = next(Draft202012Validator(schema).iter_errors(arguments), None)
    if error is not None:
        path = ".".join(str(part) for part in error.absolute_path) or "$"
        # 不把可能包含敏感值的 validator.message 放进日志或错误内容。
        raise ToolFailure("INVALID_ARGUMENTS", f"参数 {path} 未通过 {error.validator} 校验，请按工具 Schema 修正")
    return arguments
