"""运行固定场景并按明确验收条件判断；评估器不调用生成模型。"""

from time import perf_counter
from typing import Callable

from ..runtime.models import AgentState
from .models import (
    EvaluationCase, EvaluationMetrics, EvaluationResult, EvaluationSuite,
    Regression, RegressionReport, SuiteResult,
)


ModelRunner = Callable[[EvaluationCase], AgentState]


def _usage_metrics(history) -> tuple[int, int, int]:
    input_tokens = output_tokens = total_tokens = 0
    for item in history:
        if not isinstance(item, dict) or item.get("type") != "model_usage":
            continue
        usage = item.get("usage")
        if not isinstance(usage, dict):
            continue
        for name in ("input_tokens", "output_tokens", "total_tokens"):
            value = usage.get(name, 0)
            if type(value) is int and value >= 0:
                if name == "input_tokens":
                    input_tokens += value
                elif name == "output_tokens":
                    output_tokens += value
                else:
                    total_tokens += value
    return input_tokens, output_tokens, total_tokens


class EvaluationRunner:
    def __init__(self, runner: ModelRunner):
        if not callable(runner):
            raise ValueError("评估 Runner 必须可调用")
        self.runner = runner

    def evaluate(self, case: EvaluationCase) -> EvaluationResult:
        if not isinstance(case, EvaluationCase):
            raise ValueError("评估输入必须是 EvaluationCase")
        started = perf_counter()
        try:
            state = self.runner(case)
        except Exception as error:
            return EvaluationResult(
                case.case_id, False, "exception", None, None,
                EvaluationMetrics(duration_ms=(perf_counter() - started) * 1000),
                (f"runner_exception:{type(error).__name__}",), type(error).__name__,
            )
        if not isinstance(state, AgentState):
            return EvaluationResult(
                case.case_id, False, "invalid_output", None, None,
                EvaluationMetrics(duration_ms=(perf_counter() - started) * 1000),
                ("runner_did_not_return_AgentState",),
            )
        input_tokens, output_tokens, total_tokens = _usage_metrics(state.history)
        metrics = EvaluationMetrics(
            int(state.model_call_count), int(state.tool_call_count), int(state.fix_count),
            int(state.replan_count), (perf_counter() - started) * 1000,
            input_tokens, output_tokens, total_tokens,
        )
        failures = []
        expected = case.expectation
        if state.status != expected.status:
            failures.append(f"status:{state.status.value}!={expected.status.value}")
        if expected.stop_reason is not None and state.stop_reason != expected.stop_reason:
            failures.append(f"stop_reason:{state.stop_reason}!={expected.stop_reason}")
        if expected.final_answer is not None and state.final_answer != expected.final_answer:
            failures.append("final_answer_mismatch")
        missing = set(expected.required_transitions) - set(state.transitions)
        if missing:
            failures.append("missing_transitions:" + ",".join(sorted(missing)))
        for name, actual, minimum, maximum in (
            ("model_calls", metrics.model_calls, expected.min_model_calls, expected.max_model_calls),
            ("tool_calls", metrics.tool_calls, expected.min_tool_calls, expected.max_tool_calls),
            ("fixes", metrics.fixes, expected.min_fixes, None),
            ("replans", metrics.replans, expected.min_replans, None),
        ):
            if actual < minimum:
                failures.append(f"{name}_below_min:{actual}<{minimum}")
            if maximum is not None and actual > maximum:
                failures.append(f"{name}_above_max:{actual}>{maximum}")
        return EvaluationResult(
            case.case_id, not failures, state.status.value, state.stop_reason,
            state.final_answer, metrics, tuple(failures),
        )

    def run_suite(self, suite: EvaluationSuite) -> SuiteResult:
        if not isinstance(suite, EvaluationSuite):
            raise ValueError("批量评估输入必须是 EvaluationSuite")
        return SuiteResult.from_results(
            suite.suite_id, (self.evaluate(case) for case in suite.cases)
        )

    @staticmethod
    def compare(baseline: SuiteResult, current: SuiteResult) -> RegressionReport:
        if baseline.suite_id != current.suite_id:
            raise ValueError("只能比较同一评估套件")
        before = {result.case_id: result for result in baseline.results}
        after = {result.case_id: result for result in current.results}
        regressions, new_passes = [], []
        for case_id, old in before.items():
            new = after.get(case_id)
            if new is None:
                continue
            if old.passed and not new.passed:
                regressions.append(Regression(case_id, "pass_to_fail", ";".join(new.failures)))
            if not old.passed and new.passed:
                new_passes.append(case_id)
            if old.metrics.total_tokens and new.metrics.total_tokens > old.metrics.total_tokens * 1.25:
                regressions.append(Regression(
                    case_id, "token_regression",
                    f"{new.metrics.total_tokens}>{old.metrics.total_tokens}",
                ))
            if old.metrics.duration_ms and new.metrics.duration_ms > old.metrics.duration_ms * 1.5:
                regressions.append(Regression(
                    case_id, "latency_regression",
                    f"{new.metrics.duration_ms:.1f}>{old.metrics.duration_ms:.1f}",
                ))
        return RegressionReport(
            tuple(regressions), tuple(new_passes), tuple(sorted(set(before) - set(after)))
        )
