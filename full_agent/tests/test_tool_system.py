import json
import unittest
from dataclasses import replace

from full_agent.core.models import ExecutionContext
from full_agent.tool_system.approval import ApprovalDecision, CallbackApproval
from full_agent.tool_system.adapters import (
    from_responses_call,
    to_responses_output,
    to_responses_tool,
)
from full_agent.tool_system.builtin.calculator import CALCULATOR_SPEC, calculate
from full_agent.tool_system.errors import ToolDefinitionError
from full_agent.tool_system.executor import ToolExecutor
from full_agent.tool_system.factory import create_readonly_executor, create_tool_registry
from full_agent.tool_system.models import ToolCall, ToolSpec
from full_agent.tool_system.policy import ToolPolicy


CONTEXT = ExecutionContext(user_id="user", session_id="session", run_id="run")
EMPTY_SCHEMA = {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}
BUILTIN_NAMES = {"calculate", "read", "write", "fetch", "web_search", "shell"}
READONLY_NAMES = {"calculate", "read", "fetch", "web_search"}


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

    def test_sensitive_tool_requires_explicit_approval_and_denial_is_auditable(self):
        calls, requests = [], []
        spec = ToolSpec("write_note", "write note", EMPTY_SCHEMA, permission="write")
        def approval(request):
            requests.append(request)
            return ApprovalDecision(False, "用户没有批准写入")
        executor = ToolExecutor(
            policy=ToolPolicy(
                allowed_tools=frozenset({"write_note"}),
                allowed_permissions=frozenset({"write"}),
            ),
            approval=CallbackApproval(approval),
        )
        executor.register(spec, lambda: calls.append("write"))
        result = executor.execute(ToolCall("call-1", "write_note", "{}"), CONTEXT)
        self.assertEqual(result.error_code, "APPROVAL_DENIED")
        self.assertEqual(result.error, "用户没有批准写入")
        self.assertEqual(calls, [])
        self.assertEqual(requests[0].call.call_id, "call-1")

    def test_approval_does_not_change_readonly_or_approved_write_execution(self):
        calls = []
        executor = ToolExecutor(
            policy=ToolPolicy(
                allowed_tools=frozenset({"read_note", "write_note"}),
                allowed_permissions=frozenset({"read_only", "write"}),
            ),
            approval=CallbackApproval(lambda _: True),
        )
        executor.register(ToolSpec("read_note", "read", EMPTY_SCHEMA), lambda: calls.append("read"))
        executor.register(
            ToolSpec("write_note", "write", EMPTY_SCHEMA, permission="write"),
            lambda: calls.append("write"),
        )
        self.assertTrue(executor.execute(ToolCall("r", "read_note", "{}"), CONTEXT).success)
        self.assertTrue(executor.execute(ToolCall("w", "write_note", "{}"), CONTEXT).success)
        self.assertEqual(calls, ["read", "write"])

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


class ToolFactoryTest(unittest.TestCase):
    def test_registry_instances_are_independent(self):
        first = create_tool_registry()
        second = create_tool_registry()

        self.assertIsNot(first, second)
        self.assertEqual({spec.name for spec in first.list_specs()}, BUILTIN_NAMES)
        self.assertEqual({spec.name for spec in second.list_specs()}, BUILTIN_NAMES)

        first.register(ToolSpec("extra", "extra tool", EMPTY_SCHEMA), lambda: None)
        self.assertIsNone(second.get("extra"))

    def test_readonly_factory_filters_permissions_and_records_events(self):
        registry = create_tool_registry()
        events = RecordingEvents()
        calls = []

        def read_note():
            calls.append("read")
            return {"note": "hello"}

        def write_note():
            calls.append("write")

        def delete_note():
            calls.append("delete")

        registry.register(ToolSpec("read_note", "read note", EMPTY_SCHEMA), read_note)
        registry.register(
            ToolSpec("write_note", "write note", EMPTY_SCHEMA, permission="write"),
            write_note,
        )
        registry.register(
            ToolSpec("delete_note", "delete note", EMPTY_SCHEMA, permission="destructive"),
            delete_note,
        )
        executor = create_readonly_executor(registry, events=events)

        self.assertEqual(
            {spec.name for spec in executor.list_specs()}, READONLY_NAMES | {"read_note"}
        )
        result = executor.execute(ToolCall("read", "read_note", "{}"), CONTEXT)
        self.assertTrue(result.success)
        self.assertEqual(result.data, {"note": "hello"})
        for name in ("write_note", "delete_note"):
            with self.subTest(tool=name):
                result = executor.execute(ToolCall(name, name, "{}"), CONTEXT)
                self.assertEqual(result.error_code, "PERMISSION_DENIED")

        self.assertEqual(calls, ["read"])
        self.assertEqual(
            [event.name for event in events.events],
            ["tool.started", "tool.completed", "tool.started", "tool.failed",
             "tool.started", "tool.failed"],
        )

    def test_readonly_authorization_is_a_creation_time_snapshot(self):
        registry = create_tool_registry()
        executor = create_readonly_executor(registry)
        calls = []

        def late_tool():
            calls.append("late")
            return "available"

        registry.register(ToolSpec("late_tool", "late tool", EMPTY_SCHEMA), late_tool)
        call = ToolCall("late", "late_tool", "{}")

        self.assertEqual({spec.name for spec in executor.list_specs()}, READONLY_NAMES)
        self.assertEqual(executor.execute(call, CONTEXT).error_code, "PERMISSION_DENIED")
        self.assertEqual(calls, [])

        updated_executor = create_readonly_executor(registry)
        result = updated_executor.execute(call, CONTEXT)
        self.assertTrue(result.success)
        self.assertEqual(result.data, "available")
        self.assertEqual(calls, ["late"])
        self.assertEqual(executor.execute(call, CONTEXT).error_code, "PERMISSION_DENIED")
        self.assertEqual(calls, ["late"])

    def test_shared_registry_supports_independent_policies(self):
        registry = create_tool_registry()
        registry.register(ToolSpec("read_note", "read note", EMPTY_SCHEMA), lambda: "note")
        readonly = create_readonly_executor(registry)
        restricted = ToolExecutor(
            registry=registry,
            policy=ToolPolicy(allowed_tools=frozenset({"calculate"})),
        )
        default_denied = ToolExecutor(registry=registry)
        call = ToolCall("read", "read_note", "{}")

        self.assertTrue(readonly.execute(call, CONTEXT).success)
        self.assertEqual(restricted.execute(call, CONTEXT).error_code, "PERMISSION_DENIED")
        self.assertEqual([spec.name for spec in restricted.list_specs()], ["calculate"])
        self.assertEqual(default_denied.list_specs(), [])
        self.assertEqual(default_denied.execute(call, CONTEXT).error_code, "PERMISSION_DENIED")
        self.assertTrue(readonly.execute(call, CONTEXT).success)


if __name__ == "__main__":
    unittest.main()
