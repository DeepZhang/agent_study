from ..llm.client import ModelClient
from .manager import PlanningManager
from .planner import ModelPlanGenerator


def create_planning_service(model: ModelClient) -> PlanningManager:
    return PlanningManager(ModelPlanGenerator(model))
