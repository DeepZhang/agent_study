"""从服务端实际 usage 学习估算误差，只调整未来预算，不回写旧快照估算值。"""

from collections import deque
import math
from threading import Lock

from .models import ContextBudget


class UsageCalibrationError(ValueError):
    pass


class UsageCalibrator:
    def __init__(self, *, window: int = 12, max_extra_ratio: float = 0.5):
        if type(window) is not int or window < 1 or not 0 <= max_extra_ratio <= 1:
            raise ValueError("usage 校准窗口或额外余量比例无效")
        self.window, self.max_extra_ratio = window, max_extra_ratio
        self._ratios = deque(maxlen=window)
        self._last_estimate = 0
        self._lock = Lock()

    def observe(self, estimated_input_tokens: int, usage: dict) -> float | None:
        if type(estimated_input_tokens) is not int or estimated_input_tokens <= 0:
            return None
        actual = usage.get("input_tokens") if isinstance(usage, dict) else None
        if type(actual) is not int or actual <= 0:
            return None
        ratio = actual / estimated_input_tokens
        if not math.isfinite(ratio) or ratio <= 0:
            raise UsageCalibrationError("usage 校准比例无效")
        with self._lock:
            self._ratios.append(ratio)
            self._last_estimate = estimated_input_tokens
        return ratio

    def adjust_budget(self, budget: ContextBudget) -> ContextBudget:
        with self._lock:
            if not self._ratios or not self._last_estimate:
                return budget
            observed_ratio = max(self._ratios)
            extra = math.ceil(
                min(self.max_extra_ratio, max(0.0, observed_ratio - 1.0))
                * self._last_estimate
            )
        if not extra:
            return budget
        return ContextBudget(
            budget.window_tokens,
            budget.output_reserve,
            min(
                budget.window_tokens - budget.output_reserve - 1,
                budget.safety_margin + extra,
            ),
        )
