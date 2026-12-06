import math
import operator

from ..errors import ToolFailure
from ..models import ToolSpec


CALCULATOR_SPEC = ToolSpec(
    name="calculate",
    description=("对两个有限数字执行一次精确到 Python 数值类型的加、减、乘或除运算。"
                 "用于数值计算，不用于事实查询、货币汇率或单位换算。"
                 "返回 result 字段；除零、溢出返回业务错误。浮点数使用普通浮点精度。"),
    parameters={
        "type": "object",
        "properties": {
            "operation": {"type": "string", "enum": ["add", "subtract", "multiply", "divide"],
                          "description": "运算类型"},
            "a": {"type": "number", "description": "第一个数，除法的被除数"},
            "b": {"type": "number", "description": "第二个数，除法的除数"},
        },
        "required": ["operation", "a", "b"],
        "additionalProperties": False,
    },
    idempotent=True,
)


def calculate(operation: str, a: int | float, b: int | float) -> dict[str, int | float]:
    operations = {"add": operator.add, "subtract": operator.sub,
                  "multiply": operator.mul, "divide": operator.truediv}
    try:
        result = operations[operation](a, b)
        if isinstance(result, float) and not math.isfinite(result):
            raise OverflowError
        return {"result": result}
    except ZeroDivisionError as error:
        raise ToolFailure("DIVISION_BY_ZERO", "除数 b 不能为零，请修正参数") from error
    except OverflowError as error:
        raise ToolFailure("NUMERIC_OVERFLOW", "计算结果超出可支持的数字范围") from error
