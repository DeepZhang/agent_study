"""真实团队队列和独立 Worker 的应用集成测试，只替换生成模型。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
import unittest
from unittest.mock import patch

from full_agent.application.demo import seed_demo
from full_agent.application.learning import LearningProfile
from full_agent.application.team import create_team_application
from full_agent.application.team_demo import TeamLearningDemonstrationModel
from full_agent.observability.store import InMemoryEventStore
from full_agent.runtime.models import RunLimits
from full_agent.runtime.sqlite_store import SQLiteCheckpointStore
from full_agent.team_system.models import TeamPolicy


class TeamApplicationTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def open(self, user_id="alice", **kwargs):
        app = create_team_application(self.directory, user_id=user_id, **kwargs)
        self.addCleanup(app.close)
        return app

    def completed(self, **kwargs):
        app = self.open(**kwargs)
        seed_demo(app.host)
        snapshot = app.run()
        self.assertEqual(snapshot["status"], "completed", snapshot)
        return app, snapshot

    def state(self, app, snapshot, task_id):
        run_id = next(task["run_id"] for task in snapshot["tasks"] if task["task_id"] == task_id)
        store = SQLiteCheckpointStore(app.directory / "team/workers.sqlite3")
        try:
            return store.load(run_id)
        finally:
            store.close()

    def test_complete_scene_routes_messages_and_verifies_real_dependency_reads(self):
        events = InMemoryEventStore()
        app, snapshot = self.completed(events=events)
        self.assertEqual([task["agent_id"] for task in snapshot["tasks"]],
                         ["research-worker", "planner-worker"])
        self.assertEqual([task["result"]["model_calls"] for task in snapshot["tasks"]], [3, 4])
        self.assertEqual([task["result"]["tool_calls"] for task in snapshot["tasks"]], [5, 2])
        self.assertEqual([day["topic"] for day in snapshot["answer"]["days"]], ["记忆系统", "规划与推理", "RAG"])
        research = self.state(app, snapshot, "research")
        planner = self.state(app, snapshot, "plan")
        self.assertNotEqual(research.context.run_id, planner.context.run_id)
        self.assertEqual(research.context.user_id, planner.context.user_id)
        calls = list(planner.executed_calls.values())
        self.assertEqual({tool.name for tool in calls}, {"read_team_artifact", "calculate"})
        self.assertTrue(all(tool.result.success for tool in calls))
        self.assertTrue(any(binding["ref"]["name"] == "team_learning_plan"
                            for binding in planner.skill_bindings.values()))
        snapshots = [item for item in planner.history if item.get("type") == "context_snapshot"
                     and item["phase"] == "build"]
        self.assertTrue(all("team-dependency:research" in item["selected_ids"] for item in snapshots))
        self.assertTrue(all(any(key.startswith("learning-profile:") for key in item["selected_ids"])
                            for item in snapshots))
        messages = app.coordinator.bus.results(snapshot["team_id"])
        self.assertEqual(len(messages), 2)
        self.assertTrue(all(message["correlation_id"] for message in messages))
        worker_events = [event for event in events.all() if event.payload.get("team_run_id") == snapshot["team_id"]]
        self.assertTrue(any(event.payload.get("task_id") == "plan" and event.name == "tool.completed"
                            for event in worker_events))
        # 不把研究 Worker 的完整模型历史交给计划 Worker。
        requests = [item["request"] for item in planner.history if item.get("type") == "model_request"]
        self.assertNotIn("至少三条不同且有效的原文证据", json.dumps(requests, ensure_ascii=False))
        self.assertEqual(app.host._profile().value["completed_topics"], ["工具调用"])

    def test_restart_pending_team_and_completed_team_without_reexecution(self):
        app = self.open()
        seed_demo(app.host)
        team_id = app.submit(session_id="learning-team")
        app.close()
        app = self.open()
        first = app.resume(team_id)
        self.assertEqual(first["status"], "completed")
        app.close()
        def forbidden(role):
            raise AssertionError("已完成任务不能再创建模型")
        app = self.open(model_factory=forbidden)
        self.assertEqual(app.resume(team_id)["answer"], first["answer"])
        self.assertEqual(app.resume(team_id)["answer"], first["answer"])
        conversation = app.host.memory.get_conversation("alice", "learning-team", limit=1000)
        self.assertEqual(sum(message.payload.get("type") == "team_application_input" for message in conversation), 1)
        self.assertEqual(sum(message.payload.get("type") == "team_application_output" for message in conversation), 1)

    def test_resume_keeps_completed_research_and_only_executes_planner(self):
        app = self.open()
        seed_demo(app.host)
        team_id = app.submit()
        app.coordinator.tick(team_id)
        app.coordinator.runner.run_one("research-worker", team_id)
        self.assertEqual(app.status(team_id)["tasks"][0]["status"], "completed")
        app.close()
        roles = []
        def factory(role):
            roles.append(role)
            return TeamLearningDemonstrationModel(role)
        app = self.open(model_factory=factory)
        result = app.resume(team_id)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(roles, ["planner"])

    def test_research_failure_blocks_planner(self):
        roles = []
        def factory(role):
            roles.append(role)
            return TeamLearningDemonstrationModel(role)
        app = self.open(model_factory=factory)
        app.host.remember_profile(LearningProfile(("工具调用",)))
        result = app.run(limits=RunLimits(max_model_calls=8, max_tool_calls=12, max_fixes=0))
        self.assertEqual(result["status"], "failed")
        self.assertEqual([task["status"] for task in result["tasks"]], ["exhausted", "blocked"])
        self.assertIsNone(result["answer"])
        self.assertEqual(roles, ["research"])

    def test_wrong_plan_time_is_rejected_and_fixed_with_new_read_and_calculation(self):
        class WrongOnce(TeamLearningDemonstrationModel):
            wrong = False
            def _verify(self, content):
                if self.role == "planner" and "days" in content and not self.wrong:
                    self.wrong = True
                    content["days"][0]["activities"][0]["minutes"] += 1
                return super()._verify(content)
        app, snapshot = self.completed(model_factory=WrongOnce)
        state = self.state(app, snapshot, "plan")
        self.assertEqual(state.fix_count, 1)
        self.assertEqual(state.tool_call_count, 4)
        self.assertTrue(any(attempt.verification and not attempt.verification.passed for attempt in state.attempts))

    def test_forged_research_content_is_rejected(self):
        class Forged(TeamLearningDemonstrationModel):
            def _verify(self, content):
                if "evidence" in content and content["evidence"]:
                    content["evidence"][0]["content"] = "不存在于原文中的虚构知识内容"
                return super()._verify(content)
        app = self.open(model_factory=Forged)
        seed_demo(app.host)
        result = app.run(limits=RunLimits(max_fixes=0, max_model_calls=8, max_tool_calls=10))
        self.assertNotEqual(result["status"], "completed")
        self.assertEqual(result["tasks"][1]["status"], "blocked")

    def test_profile_change_before_resume_stops_before_worker_creation(self):
        app = self.open()
        seed_demo(app.host)
        team_id = app.submit()
        app.host.remember_profile(LearningProfile(("工具调用", "记忆系统")))
        with self.assertRaisesRegex(ValueError, "档案已经变更"):
            app.resume(team_id)
        self.assertTrue(all(task["status"] == "pending" for task in app.status(team_id)["tasks"]))

    def test_cancel_before_execution_does_not_create_models(self):
        def forbidden(role):
            raise AssertionError("取消后不应创建模型")
        app = self.open(model_factory=forbidden)
        seed_demo(app.host)
        team_id = app.submit()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(app.cancel, team_id).result()
        result = app.resume(team_id)
        self.assertEqual(result["status"], "cancelled")
        self.assertTrue(all(task["status"] == "cancelled" for task in result["tasks"]))

    def test_cancel_during_research_blocks_plan_and_releases_resources(self):
        class Cancelling(TeamLearningDemonstrationModel):
            app = None
            team_id = None
            def respond(self, request):
                self.app.cancel(self.team_id)
                return super().respond(request)
        model = Cancelling("research")
        app = self.open(model_factory=lambda role: model)
        seed_demo(app.host)
        team_id = app.submit()
        model.app, model.team_id = app, team_id
        result = app.resume(team_id)
        self.assertEqual(result["status"], "cancelled")
        self.assertIsNone(result["answer"])
        self.assertEqual(result["tasks"][1]["status"], "cancelled")

    def test_team_reservation_budget_is_checked_before_submission(self):
        app = self.open()
        seed_demo(app.host)
        with self.assertRaisesRegex(ValueError, "模型调用预留"):
            app.submit(policy=TeamPolicy(max_model_calls=2))

    def test_team_budgets_are_split_and_cannot_exceed_user_task_contract(self):
        app = self.open()
        seed_demo(app.host)
        limits = RunLimits(max_model_calls=9, max_tool_calls=7, max_seconds=10)
        team_id = app.submit(limits=limits)
        specs = [json.loads(row["spec"]) for row in app.coordinator.store.tasks(team_id)]
        self.assertEqual(sum(spec["limits"]["max_model_calls"] for spec in specs), 9)
        self.assertEqual(sum(spec["limits"]["max_tool_calls"] for spec in specs), 7)
        self.assertLessEqual(app.coordinator.store.team(team_id)["deadline"], time() + limits.max_seconds)
        larger = app.submit(limits=limits,
            policy=TeamPolicy(max_model_calls=10, max_tool_calls=10, max_seconds=50))
        policy = json.loads(app.coordinator.store.team(larger)["policy"])
        self.assertEqual(policy["max_model_calls"], 9)
        self.assertEqual(policy["max_tool_calls"], 7)
        self.assertEqual(policy["max_seconds"], 10)

    def test_persisted_team_deadline_is_not_extended_by_resume(self):
        app = self.open()
        seed_demo(app.host)
        team_id = app.submit()
        original_clock = app.coordinator.store.clock
        app.coordinator.store.clock = lambda: original_clock() + 1000
        result = app.resume(team_id)
        self.assertEqual(result["status"], "cancelled")
        self.assertIsNone(result["answer"])

    def test_pending_plan_rejects_new_document_version(self):
        app = self.open()
        seed_demo(app.host)
        team_id = app.submit(limits=RunLimits(max_fixes=0, max_model_calls=8, max_tool_calls=10))
        app.coordinator.tick(team_id)
        app.coordinator.runner.run_one("research-worker", team_id)
        first = app.status(team_id)
        reference = first["tasks"][0]["result"]["artifact"]
        research = json.loads(app.coordinator.store.artifact(team_id, reference["artifact_id"])["content"])
        for evidence in research["evidence"]:
            document = app.host.rag.get_chunk(evidence["chunk_id"])
            app.host.rag.remove_document(document.document_id)
        result = app.resume(team_id)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["answer"])

    def test_worker_resources_are_closed_in_own_execution_thread(self):
        import threading
        import full_agent.application.team as team_module
        original = team_module.create_application
        opened, closed = [], []
        host_thread = threading.get_ident()
        def create(*args, **kwargs):
            app = original(*args, **kwargs)
            owner = threading.get_ident()
            opened.append((app, owner))
            original_close = app.close
            def close():
                if not app._closed:
                    closed.append((app, threading.get_ident()))
                original_close()
            app.close = close
            return app
        with patch.object(team_module, "create_application", side_effect=create):
            app, snapshot = self.completed()
        workers = [(resource, owner) for resource, owner in opened if owner != host_thread]
        self.assertEqual(len(workers), 2)
        self.assertTrue(all((resource, owner) in closed and resource._closed for resource, owner in workers))
        self.assertFalse(app.host._closed)

    def test_dependencies_are_read_even_when_preview_is_truncated(self):
        app = self.open()
        seed_demo(app.host)
        result = app.run(policy=TeamPolicy(dependency_chars=2))
        self.assertEqual(result["status"], "completed")
        planner = self.state(app, result, "plan")
        self.assertTrue(any(tool.name == "read_team_artifact" and tool.result.success
                            for tool in planner.executed_calls.values()))

    def test_worker_resources_are_closed_after_model_failure(self):
        import full_agent.application.team as team_module
        original = team_module.create_application
        resources = []
        class FailingModel(TeamLearningDemonstrationModel):
            def respond(self, request):
                raise RuntimeError("模拟模型服务失败")
        def create(*args, **kwargs):
            app = original(*args, **kwargs)
            resources.append(app)
            return app
        with patch.object(team_module, "create_application", side_effect=create):
            app = self.open(model_factory=FailingModel)
            seed_demo(app.host)
            result = app.run()
        self.assertEqual(result["status"], "failed")
        self.assertTrue(all(resource._closed for resource in resources if resource is not app.host))
        self.assertFalse(app.host._closed)

    def test_live_configuration_creates_and_closes_independent_worker_clients(self):
        config_path = self.directory / "config.json"
        config_path.write_text(json.dumps({"model": "test", "base_url": "https://example.invalid/v1", "key": "xxx"}))
        opened, closed = [], []
        def model_client(config):
            from types import SimpleNamespace
            role = "research" if not opened else "planner"
            model = TeamLearningDemonstrationModel(role)
            model.client = SimpleNamespace(close=lambda: closed.append(role))
            opened.append((role, config.model))
            return model
        with patch("full_agent.llm.responses.ResponsesModelClient", side_effect=model_client):
            app = self.open(live=True, config_path=config_path)
            self.assertEqual(opened, [])
            seed_demo(app.host)
            result = app.run()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(opened, [("research", "test"), ("planner", "test")])
        self.assertEqual(closed, ["research", "planner"])

    def test_team_honors_confirmed_daily_minutes(self):
        app = self.open()
        seed_demo(app.host)
        app.host.remember_profile(LearningProfile(("工具调用",), 30))
        result = app.run()
        self.assertEqual(result["status"], "completed")
        self.assertTrue(all(sum(activity["minutes"] for activity in day["activities"]) == 30
                            for day in result["answer"]["days"]))

    def test_identity_and_live_offline_scopes_are_isolated(self):
        app, snapshot = self.completed()
        bob = self.open(user_id="bob")
        with self.assertRaises(KeyError):
            bob.status(snapshot["team_id"])
        with self.assertRaises(KeyError):
            bob.cancel(snapshot["team_id"])
        self.assertEqual(bob.host.rag.search("记忆系统"), [])

    def test_cli_status_and_cancel_need_no_configuration_or_model(self):
        from full_agent.application.cli import add_commands, execute
        import argparse
        app = self.open()
        seed_demo(app.host)
        team_id = app.submit()
        parser = argparse.ArgumentParser()
        add_commands(parser)
        for command in ("team-status", "team-cancel"):
            args = parser.parse_args([command, team_id, "--data-dir", str(self.directory),
                                      "--user-id", "alice", "--config", "/nonexistent", "--semantic"])
            with patch("full_agent.application.team.create_team_application", side_effect=AssertionError()), redirect_stdout(StringIO()):
                self.assertEqual(execute(args), 0)
        self.assertEqual(app.status(team_id)["status"], "cancelled")

    def test_semantic_mode_is_rejected_until_central_index_ownership_exists(self):
        with self.assertRaisesRegex(ValueError, "独立 Worker"):
            self.open(semantic=True)

    def test_no_implicit_profile_or_knowledge(self):
        app = self.open()
        self.assertEqual(app.host.rag.search("学习"), [])
        with self.assertRaisesRegex(ValueError, "尚无学习档案"):
            app.submit()

    def test_partial_read_cannot_be_used_as_complete_research_evidence(self):
        from full_agent.application.team_learning import team_artifact_evidence
        from full_agent.planning_system.models import ExecutedTool, StepResult
        from full_agent.tool_system.models import ToolResult
        item = {"chunk_id": "c", "version_id": "v", "content": "真实片段"}
        content = json.dumps({"evidence": [item]})
        result = StepResult("", tool_results=[ExecutedTool("read_team_artifact", "{}",
            ToolResult("call", True, {"content": content[:10], "next_offset": 10}))])
        self.assertFalse(team_artifact_evidence([result]))


if __name__ == "__main__":
    unittest.main()
