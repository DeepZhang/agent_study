import json
import unittest
from dataclasses import replace

from full_agent.core.models import ExecutionContext
from full_agent.tool_system.adapters import (
    from_responses_call,
    to_responses_output,
    to_responses_tool,
)
from full_agent.tool_system.builtin.calculator import CALCULATOR_SPEC, calculate
from full_agent.tool_system.errors import ToolDefinitionError
from full_agent.tool_system.executor import ToolExecutor
from full_agent.tool_system.models import ToolCall, ToolSpec
from full_agent.tool_system.policy import ToolPolicy


CONTEXT = ExecutionContext(user_id="user", session_id="session", run_id="run")
EMPTY_SCHEMA = {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}


class RecordingEvents:
    def __init__(self):
        self.events = []

    def emit(self, event):
        self.events.append(event)


class ToolSystemTest(unittest.TestCase):
    def make_executor(self, allowed=("calculate",)):
        events = RecordingEvents()
        executor = ToolExecutor(
            policy=ToolPolicy(allowed_tools=frozenset(allowed)), events=events
        )
        executor.register(CALCULATOR_SPEC, calculate)
        return executor, events

    def test_successful_call_and_responses_adapter(self):
        executor, events = self.make_executor()
        result = executor.execute(
            ToolCall("call-1", "calculate", '{"operation":"add","a":12,"b":8}'),
            CONTEXT,
        )

        self.assertTrue(result.success)
        self.assertEqual(result.data, {"result": 20})
        self.assertEqual([event.name for event in events.events], ["tool.started", "tool.completed"])
        output = to_responses_output(result)
        self.assertEqual(output["call_id"], "call-1")
        self.assertTrue(json.loads(output["output"])["success"])

    def test_invalid_arguments_are_not_coerced(self):
        executor, _ = self.make_executor()
        result = executor.execute(
            ToolCall("call-1", "calculate", '{"operation":"add","a":"12","b":8}'),
            CONTEXT,
        )

        self.assertFalse(result.success)
        self.assertEqual(result.error_code, "INVALID_ARGUMENTS")
        self.assertIn("a", result.error)

    def test_business_failure_is_returned_to_model(self):
        executor, _ = self.make_executor()
        result = executor.execute(
            ToolCall("call-1", "calculate", '{"operation":"divide","a":1,"b":0}'),
            CONTEXT,
        )

        self.assertEqual(result.error_code, "DIVISION_BY_ZERO")
        self.assertFalse(result.retryable)

    def test_unknown_tool_and_permission_denial(self):
        executor, _ = self.make_executor()
        self.assertEqual(
            executor.execute(ToolCall("call-1", "missing", "{}"), CONTEXT).error_code,
            "UNKNOWN_TOOL",
        )

        denied = ToolExecutor(
            policy=ToolPolicy(allowed_tools=frozenset(), allowed_permissions=frozenset({"write"}))
        )
        denied.register(CALCULATOR_SPEC, calculate)
        result = denied.execute(
            ToolCall("call-2", "calculate", '{"operation":"add","a":1,"b":2}'),
            CONTEXT,
        )
        self.assertEqual(result.error_code, "PERMISSION_DENIED")
        self.assertEqual(denied.list_specs(), [])

    def test_duplicate_and_invalid_definition_fail_at_registration(self):
        executor, _ = self.make_executor()
        with self.assertRaises(ToolDefinitionError):
            executor.register(CALCULATOR_SPEC, calculate)
        with self.assertRaises(ToolDefinitionError):
            executor.register(replace(CALCULATOR_SPEC, timeout_seconds=1), calculate)

    def test_unexpected_exception_is_sanitized(self):
        def explode():
            raise RuntimeError("secret value must stay local")

        executor = ToolExecutor(policy=ToolPolicy(allowed_tools=frozenset({"explode"})))
        executor.register(ToolSpec("explode", "test failure", EMPTY_SCHEMA), explode)
        with self.assertLogs("full_agent.tool_system.executor", level="ERROR"):
            result = executor.execute(ToolCall("call-1", "explode", "{}"), CONTEXT)

        self.assertEqual(result.error_code, "EXECUTION_ERROR")
        self.assertNotIn("secret", result.error)

    def test_non_serializable_output_fails(self):
        executor = ToolExecutor(policy=ToolPolicy(allowed_tools=frozenset({"bad_output"})))
        executor.register(ToolSpec("bad_output", "test output", EMPTY_SCHEMA), lambda: object())
        result = executor.execute(ToolCall("call-1", "bad_output", "{}"), CONTEXT)
        self.assertEqual(result.error_code, "INVALID_OUTPUT")

    def test_responses_conversion(self):
        tool = to_responses_tool(CALCULATOR_SPEC)
        self.assertEqual(tool["type"], "function")
        self.assertEqual(tool["name"], "calculate")
        self.assertFalse(tool["strict"])

        call = from_responses_call(
            {
                "type": "function_call",
                "call_id": "call-1",
                "name": "calculate",
                "arguments": "{}",
            }
        )
        self.assertEqual(call.call_id, "call-1")


if __name__ == "__main__":
    unittest.main()
