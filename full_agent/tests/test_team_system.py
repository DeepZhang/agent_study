from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest

from full_agent.observability.store import InMemoryEventStore
from full_agent.runtime.models import RunLimits
from full_agent.runtime.sqlite_store import SQLiteCheckpointStore
from full_agent.team_system.__main__ import example_registry, example_tasks, TeamDemoModel
from full_agent.team_system.bus import SQLiteMessageBus
from full_agent.team_system.context import DependencyContext
from full_agent.team_system.factory import create_team_service
from full_agent.team_system.models import AgentDescriptor, AgentTask, LeaseLost, TeamPolicy
from full_agent.team_system.registry import AgentRegistry
from full_agent.team_system.router import AgentRouter
from full_agent.team_system.store import SQLiteTeamStore


class TeamSystemTest(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.registry = example_registry()
        self.events = InMemoryEventStore()
        self.team = create_team_service(self.root, self.registry, events=self.events)
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.team.store.close)

    def submit(self, tasks=None, **kwargs):
        return self.team.submit(tasks or example_tasks(), user_id="user", session_id="session", **kwargs)

    def dispatch_sum(self, **kwargs):
        team_id = self.submit([example_tasks()[0]], **kwargs)
        route = self.team.router.dispatch(team_id, "sum")
        return team_id, route

    def test_parallel_dag_uses_real_runtime_tools_context_and_verifier(self):
        team_id = self.submit()
        self.team.tick(team_id)
        statuses = {row["task_id"]: row["status"] for row in self.team.store.tasks(team_id)}
        self.assertEqual(statuses, {"sum": "queued", "product": "queued", "combine": "pending"})
        result = self.team.run(team_id)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len({row["run_id"] for row in result["tasks"]}), 3)
        final = result["tasks"][-1]["result"]
        self.assertEqual(float(final["summary"]), 62)
        self.assertEqual(final["tool_calls"], 3)
        replies = self.team.bus.results(team_id)
        self.assertEqual(len(replies), 3)
        self.assertEqual(len({reply["correlation_id"] for reply in replies}), 3)
        worker_events = [event for event in self.events.query() if "agent_id" in event.payload]
        self.assertTrue(worker_events)
        self.assertTrue(all(event.payload["team_run_id"] == team_id for event in worker_events))

    def test_independent_workers_actually_overlap(self):
        barrier = Barrier(2)
        class ConcurrentModel(TeamDemoModel):
            def respond(self, request):
                if self.kind != "combine" and "previous_plan" in json.loads(request["input"][0]["content"]):
                    barrier.wait(timeout=5)
                return super().respond(request)
        self.registry = example_registry(ConcurrentModel)
        self.team.router.registry = self.registry
        self.team.runner.registry = self.registry
        self.assertEqual(self.team.run(self.submit())["status"], "completed")

    def test_atomic_claim_across_independent_connections(self):
        team_id, route = self.dispatch_sum()
        other = SQLiteTeamStore(self.root / "team.sqlite3")
        self.addCleanup(other.close)
        other_bus = SQLiteMessageBus(other)
        barrier = Barrier(2)
        def claim(bus):
            barrier.wait()
            return bus.claim(route["agent_id"], team_id)
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(claim, self.team.bus)
            second = pool.submit(claim, other_bus)
            values = [first.result(), second.result()]
        self.assertEqual(sum(value is not None for value in values), 1)

    def test_atomic_router_capacity_across_teams(self):
        first = self.submit([example_tasks()[0]])
        second = self.submit([example_tasks()[0]])
        other = SQLiteTeamStore(self.root / "team.sqlite3")
        self.addCleanup(other.close)
        other_router = AgentRouter(self.registry, SQLiteMessageBus(other))
        with ThreadPoolExecutor(2) as pool:
            a = pool.submit(self.team.router.dispatch, first, "sum")
            b = pool.submit(other_router.dispatch, second, "sum")
            self.assertEqual(sum(value is not None for value in [a.result(), b.result()]), 1)

    def test_router_filters_capabilities_and_load_and_records_reasons(self):
        descriptor, factory = self.registry.get("sum-worker")
        self.registry.register(replace(descriptor, agent_id="a-wrong", capabilities={"other"}), factory)
        self.registry.register(replace(descriptor, agent_id="z-other"), factory)
        first, route = self.dispatch_sum()
        self.assertEqual(route["agent_id"], "sum-worker")
        self.assertIn("capabilities", route["excluded"]["a-wrong"])
        second, route2 = self.dispatch_sum()
        self.assertEqual(route2["agent_id"], "z-other")
        self.assertIn("capacity", route2["excluded"]["sum-worker"])

    def test_recipient_isolation(self):
        team_id, _ = self.dispatch_sum()
        self.assertIsNone(self.team.bus.claim("product-worker", team_id))

    def test_dispatch_is_idempotent(self):
        team_id, _ = self.dispatch_sum()
        self.assertIsNone(self.team.router.dispatch(team_id, "sum"))
        self.assertEqual(len(self.team.store.tasks(team_id)), 1)

    def test_submit_is_idempotent_but_rejects_changed_contract(self):
        team_id = self.submit(team_id="stable")
        self.assertEqual(self.submit(team_id="stable"), team_id)
        with self.assertRaises(ValueError):
            self.submit([example_tasks()[0]], team_id="stable")

    def test_cycles_unknown_dependencies_and_duplicate_ids_rejected(self):
        task = example_tasks()[0]
        for tasks in ([task, task], [replace(task, depends_on=("missing",))],
                      [replace(task, depends_on=(task.task_id,))]):
            with self.subTest(tasks=tasks), self.assertRaises(ValueError):
                self.submit(tasks)

    def test_unknown_capabilities_and_permission_escalation_rejected(self):
        task = example_tasks()[0]
        for changed in (replace(task, required_capabilities={"unknown"}),
                        replace(task, allowed_permissions={"destructive"}),
                        replace(task, allowed_tools={"shell"})):
            with self.assertRaises(ValueError):
                self.submit([changed])

    def test_team_reserves_aggregate_budgets(self):
        with self.assertRaises(ValueError):
            self.submit(policy=TeamPolicy(max_model_calls=29))
        with self.assertRaises(ValueError):
            self.submit(policy=TeamPolicy(max_tool_calls=23))

    def test_expired_delivery_rejects_old_owner_and_preserves_run_id(self):
        now = [1000.0]
        self.team.store.clock = lambda: now[0]
        team_id, route = self.dispatch_sum(policy=TeamPolicy(lease_seconds=2))
        first = self.team.bus.claim(route["agent_id"], team_id)
        run_id = self.team.store.tasks(team_id)[0]["run_id"]
        now[0] += 3
        second = self.team.bus.claim(route["agent_id"], team_id)
        self.assertEqual(second.attempt, 2)
        self.assertNotEqual(first.lease_token, second.lease_token)
        with self.assertRaises(LeaseLost):
            self.team.bus.complete(first, {"status": "completed"}, "stale")
        self.team.bus.complete(second, {"status": "completed"}, "fresh")
        self.team.bus.complete(second, {"status": "completed"}, "duplicate")
        self.assertEqual(self.team.store.tasks(team_id)[0]["run_id"], run_id)
        self.assertEqual(len(self.team.bus.results(team_id)), 1)
        self.assertEqual(self.team.bus.results(team_id)[0]["payload"]["summary"], "fresh")

    def test_renew_keeps_delivery_owned(self):
        now = [1000.0]
        self.team.store.clock = lambda: now[0]
        team_id, route = self.dispatch_sum(policy=TeamPolicy(lease_seconds=2))
        delivery = self.team.bus.claim(route["agent_id"], team_id)
        now[0] += 1
        self.team.bus.renew(delivery)
        now[0] += 1.5
        self.assertIsNone(self.team.bus.claim(route["agent_id"], team_id))
        self.team.bus.complete(delivery, {"status": "failed", "reason": "test"})

    def test_delivery_limit_generates_one_failure_reply(self):
        now = [1000.0]
        self.team.store.clock = lambda: now[0]
        team_id, route = self.dispatch_sum(policy=TeamPolicy(lease_seconds=2, max_deliveries=1))
        self.team.bus.claim(route["agent_id"], team_id)
        now[0] += 3
        self.assertIsNone(self.team.bus.claim(route["agent_id"], team_id))
        self.assertEqual(self.team.tick(team_id)["status"], "failed")
        self.assertEqual(self.team.bus.results(team_id)[0]["payload"]["reason"], "delivery_limit")

    def test_runtime_busy_is_requeued_without_spending_delivery(self):
        team_id, route = self.dispatch_sum()
        row = self.team.store.tasks(team_id)[0]
        checkpoints = SQLiteCheckpointStore(self.root / "workers.sqlite3")
        self.addCleanup(checkpoints.close)
        owner = checkpoints.acquire_lease(row["run_id"])
        self.team.runner.run_one(route["agent_id"], team_id)
        self.assertEqual(self.team.store.tasks(team_id)[0]["status"], "queued")
        checkpoints.release_lease(row["run_id"], owner)
        self.assertEqual(self.team.run(team_id)["status"], "completed")

    def test_reopen_recovers_queued_tasks(self):
        team_id, _ = self.dispatch_sum()
        reopened = create_team_service(self.root, example_registry())
        self.addCleanup(reopened.store.close)
        self.assertEqual(reopened.resume(team_id)["status"], "completed")

    def test_completed_runtime_recovered_without_reexecuting_model(self):
        team_id, route = self.dispatch_sum()
        self.team.runner.run_one(route["agent_id"], team_id)
        # 模拟 Runtime 已成功落盘、回信事务尚未发生的崩溃窗口。
        with self.team.store.transaction() as db:
            db.execute("DELETE FROM messages WHERE team_id=? AND kind='task.result'", (team_id,))
            db.execute("DELETE FROM artifacts WHERE team_id=?", (team_id,))
            db.execute("UPDATE messages SET status='queued',lease_token=NULL WHERE team_id=?", (team_id,))
            db.execute("UPDATE tasks SET status='queued',result=NULL WHERE team_id=?", (team_id,))
        def forbidden(kind):
            model = TeamDemoModel(kind)
            def respond(request):
                raise AssertionError("完成检查点不应再次调用模型")
            model.respond = respond
            return model
        registry = example_registry(forbidden)
        self.team.runner.registry = registry
        self.assertEqual(self.team.run(team_id)["status"], "completed")

    def test_failed_worker_blocks_dependents(self):
        def wrong_model(kind):
            model = TeamDemoModel(kind)
            if kind == "sum":
                model.kind = "product"
            return model
        registry = example_registry(wrong_model)
        self.team.runner.registry = registry
        self.team.router.registry = registry
        result = self.team.run(self.submit())
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["tasks"][-1]["status"], "blocked")

    def test_cancel_before_execution_and_deadline(self):
        team_id = self.submit()
        self.team.tick(team_id)
        self.team.cancel(team_id)
        result = self.team.run(team_id)
        self.assertEqual(result["status"], "cancelled")
        self.assertTrue(all(row["status"] == "cancelled" for row in result["tasks"]))
        now = [1000.0]
        self.team.store.clock = lambda: now[0]
        expired = self.submit(policy=TeamPolicy(max_seconds=1))
        now[0] += 2
        self.assertEqual(self.team.tick(expired)["status"], "cancelled")

    def test_cancel_running_worker_is_cooperative(self):
        entered, release = Event(), Event()
        class PausedModel(TeamDemoModel):
            def respond(self, request):
                entered.set()
                release.wait(5)
                return super().respond(request)
        self.team.runner.registry = example_registry(PausedModel)
        team_id, route = self.dispatch_sum()
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.team.runner.run_one, route["agent_id"], team_id)
            self.assertTrue(entered.wait(3))
            self.team.cancel(team_id)
            release.set()
            future.result(timeout=5)
        self.assertEqual(self.team.status(team_id)["status"], "cancelled")
        self.assertEqual(len(self.team.bus.results(team_id)), 1)

    def test_dependency_context_is_bounded_scoped_and_hash_checked(self):
        team_id = self.submit()
        self.team.tick(team_id)
        for agent_id in ("sum-worker", "product-worker"):
            self.team.runner.run_one(agent_id, team_id)
        task = example_tasks()[-1]
        context = DependencyContext(self.team.store, team_id, task, 2)
        self.assertEqual(sum(len(item.content["preview"]) for item in context.items), 2)
        self.assertTrue(all(item.trust_level == "external_data" for item in context.items))
        with self.assertRaises(ValueError):
            context.read("not-a-dependency")
        ref = next(iter(context.references))
        self.assertEqual(len(context.read(ref, limit=1)["content"]), 1)
        with self.assertRaises(KeyError):
            self.team.store.artifact("another-team", ref)
        with self.team.store.transaction() as db:
            db.execute("UPDATE artifacts SET content='tampered' WHERE artifact_id=?", (ref,))
        with self.assertRaises(ValueError):
            context.read(ref)

    def test_write_tasks_are_serialized_globally(self):
        descriptor, factory = self.registry.get("sum-worker")
        self.registry.register(replace(descriptor, agent_id="writer", role="write", permissions={"write"}), factory)
        write_task = replace(example_tasks()[0], task_id="write", role="write", allowed_permissions={"write"}, allowed_tools=set())
        first = self.submit([write_task])
        second = self.submit([example_tasks()[1]])
        self.assertIsNotNone(self.team.router.dispatch(first, "write"))
        self.assertIsNone(self.team.router.dispatch(second, "product"))

    def test_invalid_registration_and_policy_rejected(self):
        with self.assertRaises(ValueError):
            AgentDescriptor("bad id", "role", {"x"})
        with self.assertRaises(ValueError):
            TeamPolicy(lease_seconds=float("nan"))
        with self.assertRaises(ValueError):
            TeamPolicy(max_parallel=True)
        descriptor, factory = self.registry.get("sum-worker")
        with self.assertRaises(ValueError):
            self.registry.register(descriptor, factory)

    def test_unregistered_tool_requested_by_model_is_rejected(self):
        class EscalatingModel(TeamDemoModel):
            def respond(self, request):
                result = super().respond(request)
                initial = json.loads(request["input"][0]["content"])
                if "previous_plan" in initial:
                    from full_agent.planning_system.__main__ import text_response
                    data = json.loads(result.text)
                    data["steps"][0]["required_tools"] = ["shell"]
                    return text_response(data)
                return result
        self.team.runner.registry = example_registry(EscalatingModel)
        result = self.team.run(self.submit([example_tasks()[0]]))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["tasks"][0]["result"]["tool_calls"], 0)

    def test_non_idempotent_inflight_checkpoint_is_not_replayed(self):
        from full_agent.core.models import ExecutionContext
        from full_agent.runtime.models import AgentState, RunStatus
        team_id, _ = self.dispatch_sum()
        row = self.team.store.tasks(team_id)[0]
        checkpoints = SQLiteCheckpointStore(self.root / "workers.sqlite3")
        self.addCleanup(checkpoints.close)
        state = AgentState(ExecutionContext("user", row["run_id"], row["run_id"]), example_tasks()[0].task)
        state.status = RunStatus.RUNNING
        state.in_flight_tool = {"name": "write", "call_id": "uncertain", "idempotent": False}
        checkpoints.save(state)
        result = self.team.run(team_id)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["tasks"][0]["result"]["reason"], "side_effect_uncertain")

    def test_success_without_artifact_is_rejected(self):
        team_id, route = self.dispatch_sum()
        delivery = self.team.bus.claim(route["agent_id"], team_id)
        with self.assertRaises(ValueError):
            self.team.bus.complete(delivery, {"status": "completed"})
        self.assertEqual(self.team.store.tasks(team_id)[0]["status"], "running")


if __name__ == "__main__":
    unittest.main()
