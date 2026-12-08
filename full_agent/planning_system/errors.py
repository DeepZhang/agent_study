class PlanningError(Exception):
    """计划或模型协议不合法，不允许当作成功结果继续执行。"""


class InvalidPlan(PlanningError):
    pass


class InvalidModelOutput(PlanningError):
    pass
