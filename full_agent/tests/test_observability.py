from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from full_agent.core.models import AgentEvent, ExecutionContext
from full_agent.llm.client import ModelResponse
from full_agent.observability import FanoutEventSink, InMemoryEventStore, JsonlEventStore
from full_agent.runtime.control import RunControl
from full_agent.runtime.models import AgentState, RunLimits
from full_agent.planning_system.models import TaskSpec
from full_agent.tests.test_runtime import FunctionExecutor, registry_for, state_for
from full_agent.runtime.agent import Agent, AgentServices
from full_agent.planning_system.manager import PlanningManager
from full_agent.tests.test_planning_system import FixedGenerator
from full_agent.tests.test_runtime import plan_data
from full_agent.tool_system.executor import ToolExecutor
from full_agent.tool_system.models import ToolCall, ToolSpec
from full_agent.tool_system.policy import ToolPolicy


class ObservabilityTest(unittest.TestCase):
    def test_event_identity_and_default_payload_privacy(self):
        store = InMemoryEventStore()
        first = AgentEvent("run", "model.started", {
            "request": {"instructions": "secret prompt", "api_key": "do-not-store"},
            "reasoning": "do-not-store", "counter": "conservative",
        }, span_id="model-span")
        second = AgentEvent("run", "model.completed", {"usage": {"input_tokens": 12}}, span_id="model-span")
        store.emit(first)
        store.emit(second)

        self.assertNotEqual(first.event_id, second.event_id)
        self.assertTrue(first.timestamp.endswith("+00:00"))
        trace = store.query(run_id="run", span_id="model-span")
        self.assertEqual([event.name for event in trace], ["model.started", "model.completed"])
        self.assertEqual(trace[0].payload["content_fields_omitted"], ["request"])
        self.assertNotIn("reasoning", trace[0].payload)
        self.assertEqual(trace[1].payload["usage"]["input_tokens"], 12)

    def test_query_by_call_tool_alias_and_tool_name(self):
        store = InMemoryEventStore()
        event = AgentEvent("r", "tool.completed", {"tool_name": "read", "call_id": "call-1"})
        store.emit(event)
        self.assertEqual(store.query(tool_id="call-1")[0].event_id, event.event_id)
        self.assertEqual(store.query(event_id=event.event_id)[0].event_id, event.event_id)
        self.assertEqual(store.query(call_id="call-1")[0].event_id, event.event_id)
        self.assertEqual(store.query(tool_name="read")[0].event_id, event.event_id)
        self.assertEqual(store.query(tool_name="write"), [])

    def test_call_query_includes_model_event_that_announced_the_call(self):
        store = InMemoryEventStore()
        store.emit(AgentEvent("r", "model.completed", {"tool_call_ids": ["call-1"]}))
        store.emit(AgentEvent("r", "tool.completed", {"call_id": "call-1", "tool_name": "read"}))
        self.assertEqual([event.name for event in store.query(call_id="call-1")],
                         ["model.completed", "tool.completed"])

    def test_jsonl_survives_reopen_redacts_and_bounds_events(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            writer = JsonlEventStore(path, capture_payload=True, max_string_bytes=128)
            writer.emit(AgentEvent("r", "tool.completed", {
                "call_id": "c", "tool_name": "read", "api_key": "private",
                "result": {"text": "visible", "authorization": "Bearer abc"},
                "reasoning": "never store this",
            }, span_id="s"))
            reader = JsonlEventStore(path, capture_payload=True)
            events = reader.query(run_id="r", call_id="c")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].span_id, "s")
            self.assertEqual(events[0].payload["api_key"], "[REDACTED]")
            self.assertEqual(events[0].payload["result"]["authorization"], "[REDACTED]")
            self.assertNotIn("reasoning", events[0].payload)
            with self.assertRaises(ValueError):
                JsonlEventStore(path, max_event_bytes=20).emit(AgentEvent("r", "x"))

    def test_capture_content_is_explicit(self):
        default = InMemoryEventStore()
        capture = InMemoryEventStore(capture_payload=True)
        event = AgentEvent("r", "model.started", {"request": {"input": "hello"}})
        default.emit(event)
        capture.emit(event)
        self.assertNotIn("request", default.all()[0].payload)
        self.assertEqual(capture.all()[0].payload["request"]["input"], "hello")

    def test_runtime_events_have_run_span_step_and_verification(self):
        store = InMemoryEventStore()
        services = AgentServices(
            PlanningManager(FixedGenerator(plan_data())), FunctionExecutor(), registry_for(), events=store,
        )
        state = state_for()
        result = Agent(services).run(state)
        events = store.query(run_id=state.context.run_id)
        self.assertEqual(result.status.value, "completed")
        self.assertIn("agent.started", [event.name for event in events])
        self.assertIn("agent.finished", [event.name for event in events])
        step_started = next(event for event in events if event.name == "step.started")
        step_completed = next(event for event in events if event.name == "step.completed")
        self.assertEqual(step_started.payload["step_id"], "a")
        self.assertEqual(step_started.payload["attempt_id"], step_completed.payload["attempt_id"])
        root = next(event for event in events if event.name == "agent.started")
        finished = next(event for event in events if event.name == "agent.finished")
        self.assertEqual(root.span_id, finished.span_id)
        self.assertIsNone(root.parent_span_id)
        self.assertEqual(step_started.parent_span_id, root.span_id)
        self.assertTrue(any(event.name == "verification.completed" for event in events))

    def test_model_request_and_response_events_are_correlated(self):
        store = InMemoryEventStore()
        context = ExecutionContext("user", "session", "run")
        state = AgentState(context, TaskSpec("goal", ("check",)))

        class Model:
            model = "model-id"

            def respond(self, request):
                return ModelResponse("completed", [{"type": "message", "text": "done"}], "done",
                                     {"input_tokens": 9, "output_tokens": 2})

        control = RunControl(state, RunLimits(), events=store)
        control.respond(Model(), {"instructions": "private instruction", "input": [{"role": "user", "content": "question"}]})
        events = store.query(run_id="run")
        started = next(event for event in events if event.name == "model.started")
        completed = next(event for event in events if event.name == "model.completed")
        snapshot = next(event for event in events if event.name == "context.snapshot")
        self.assertEqual(started.span_id, completed.span_id)
        self.assertEqual(started.parent_span_id, snapshot.span_id)
        self.assertEqual(completed.payload["usage"]["input_tokens"], 9)
        self.assertEqual(completed.payload["content_fields_omitted"], ["output", "text"])

    def test_tool_start_and_end_share_span_and_can_be_queried(self):
        store = InMemoryEventStore()
        spec = ToolSpec("echo", "echo", {"type": "object", "properties": {
            "value": {"type": "string"}}, "required": ["value"], "additionalProperties": False})
        executor = ToolExecutor(policy=ToolPolicy(allowed_tools=frozenset({"echo"})), events=store)
        executor.register(spec, lambda value: {"value": value})
        result = executor.execute(ToolCall("call-7", "echo", '{"value":"hi"}'),
                                  ExecutionContext("u", "s", "r"))
        self.assertTrue(result.success)
        trace = store.query(tool_id="call-7")
        self.assertEqual([event.name for event in trace], ["tool.started", "tool.completed"])
        self.assertEqual(trace[0].span_id, trace[1].span_id)
        self.assertEqual(trace[0].event_id != trace[1].event_id, True)

    def test_fanout_continues_after_one_backend_failure(self):
        received = InMemoryEventStore()

        class Broken:
            def emit(self, event):
                raise OSError("disk full")

        fanout = FanoutEventSink([Broken(), received])
        with self.assertRaises(RuntimeError):
            fanout.emit(AgentEvent("r", "event"))
        self.assertEqual(len(received.all()), 1)


if __name__ == "__main__":
    unittest.main()
