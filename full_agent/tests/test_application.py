"""应用层的真实组件集成测试；仅替换收费生成模型。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from full_agent.application.demo import LearningDemonstrationModel, seed_demo
from full_agent.application.factory import application_directory, create_application
from full_agent.application.learning import (LearningProfile,
    task_contract, validate_learning_plan)
from full_agent.observability.store import InMemoryEventStore
from full_agent.planning_system.models import Plan, PlanStep, StepResult
from full_agent.runtime.models import RunLimits, RunStatus


class WrongTimeOnce(LearningDemonstrationModel):
    def __init__(self):
        super().__init__()
        self.corrupted = False

    def _verify(self, content):
        if "days" in content and not self.corrupted:
            content["days"][0]["activities"][0]["minutes"] += 1
            self.corrupted = True
        return super()._verify(content)


class ApplicationTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)

    def open(self, *, model=None, user_id="alice", **kwargs):
        app = create_application(self.directory, user_id=user_id, model=model, **kwargs)
        self.addCleanup(app.close)
        return app

    def completed(self, **kwargs):
        app = self.open(**kwargs)
        seed_demo(app)
        state = app.run()
        self.assertEqual(state.status, RunStatus.COMPLETED, state.stop_reason)
        return app, state

    def test_complete_scene_uses_real_memory_rag_tools_context_skill_and_events(self):
        events = InMemoryEventStore()
        app, state = self.completed(events=events)
        answer = json.loads(state.final_answer)
        self.assertEqual([day["topic"] for day in answer["days"]], ["记忆系统", "规划与推理", "RAG"])
        self.assertTrue(all(sum(activity["minutes"] for activity in day["activities"]) == 60
                            for day in answer["days"]))
        self.assertEqual(state.model_call_count, 5)
        self.assertEqual(state.tool_call_count, 6)
        self.assertEqual(len(state.skill_bindings), 2)
        for binding in state.skill_bindings.values():
            self.assertEqual(binding["ref"]["name"], "learning_plan")
        for day in answer["days"]:
            for citation in day["citations"]:
                actual = app.rag.get_chunk(citation["chunk_id"])
                self.assertEqual(actual.version_id, citation["version_id"])
                self.assertIn(citation["quote"], actual.content)
        snapshots = [item for item in state.history if item.get("type") == "context_snapshot"
                     and item["phase"] == "build"]
        self.assertTrue(snapshots)
        self.assertTrue(all(any(key.startswith("learning-profile:") for key in item["selected_ids"])
                            for item in snapshots))
        names = {event.name for event in events.query(run_id=state.context.run_id)}
        self.assertTrue({"model.started", "tool.completed", "context.snapshot", "skill.bound",
                         "verification.completed", "agent.finished"} <= names)
        # 生成的计划不会变成用户已完成的学习进度。
        self.assertEqual(app._profile().value["completed_topics"], ["工具调用"])
        working = app.memory.read_working("alice", state.context.run_id)
        self.assertEqual(working.facts["runtime.progress"]["phase"], "completed")

    def test_wrong_time_is_independently_rejected_then_fixed(self):
        app, state = self.completed(model=WrongTimeOnce())
        self.assertEqual(state.fix_count, 1)
        self.assertTrue(any(attempt.verification and not attempt.verification.passed
                            for attempt in state.attempts))
        self.assertTrue(state.task_reports[-1].passed)

    def test_replanning_reuses_verified_research(self):
        from full_agent.application.demo import text_response
        class ReplanOnce(LearningDemonstrationModel):
            revised = False

            def respond(self, request):
                data = next((json.loads(item["content"]) for item in request["input"]
                             if item.get("role") == "user" and "output_schema" in item.get("content", "")), {})
                if data.get("step", {}).get("step_id") == "compose" and not self.revised:
                    self.revised = True
                    return text_response({"action": "replan", "content": "", "invalidated_step_ids": [],
                                          "reason": "保留已验证检索步骤，重新确认最终计划步骤"})
                return super().respond(request)
        app, state = self.completed(model=ReplanOnce())
        self.assertEqual(state.replan_count, 1)
        self.assertEqual(len(state.plan_history), 2)
        self.assertEqual(state.tool_call_count, 6)
        self.assertEqual(sum(attempt.step_id == "research" for attempt in state.attempts), 1)

    @unittest.skipUnless(os.environ.get("RUN_LOCAL_EMBEDDING_TESTS") == "1", "需显式启用真实本地模型测试")
    def test_complete_scene_with_real_local_embeddings_and_qdrant(self):
        app, state = self.completed(semantic=True)
        self.assertIsNotNone(app.memory.index)
        self.assertEqual(app.memory.recall_details("alice", "学习进度").mode, "hybrid")
        self.assertEqual(app.rag.search_details("记忆系统").mode, "hybrid")
        self.assertEqual(state.status, RunStatus.COMPLETED)

    def test_restart_restores_pending_and_completed_without_replaying(self):
        model = LearningDemonstrationModel()
        app = self.open(model=model)
        seed_demo(app)
        pending = app.submit(session_id="study-session")
        self.assertEqual(model.calls, 0)
        run_id = pending.context.run_id
        app.close()
        second_model = LearningDemonstrationModel()
        app = self.open(model=second_model)
        state = app.resume(run_id)
        self.assertEqual(state.status, RunStatus.COMPLETED)
        self.assertEqual(second_model.calls, 5)
        answer = state.final_answer
        app.close()
        third_model = LearningDemonstrationModel()
        app = self.open(model=third_model)
        self.assertEqual(app.resume(run_id).final_answer, answer)
        self.assertEqual(app.resume(run_id).final_answer, answer)
        self.assertEqual(third_model.calls, 0)
        conversation = app.memory.get_conversation("alice", "study-session", limit=1000)
        self.assertEqual(sum(message.payload.get("type") == "application_input" for message in conversation), 1)
        self.assertEqual(sum(message.payload.get("type") == "application_output" for message in conversation), 1)

    def test_persisted_limits_are_used_after_restart(self):
        app = self.open()
        seed_demo(app)
        pending = app.submit(limits=RunLimits(max_model_calls=0))
        app.close()
        model = LearningDemonstrationModel()
        app = self.open(model=model)
        state = app.resume(pending.context.run_id)
        self.assertEqual(state.status, RunStatus.EXHAUSTED)
        self.assertEqual(state.stop_reason, "max_model_calls")
        self.assertEqual(model.calls, 0)

    def test_absolute_deadline_is_not_reset_by_resume(self):
        app = self.open()
        seed_demo(app)
        pending = app.submit()
        with patch("full_agent.application.service.time",
                   return_value=task_contract(pending.task)["deadline_at"] + 1):
            state = app.resume(pending.context.run_id)
        self.assertEqual(state.status, RunStatus.EXHAUSTED)
        self.assertEqual(state.stop_reason, "max_seconds")
        self.assertEqual(state.model_call_count, 0)

    def test_cancel_pending_does_not_call_model(self):
        model = LearningDemonstrationModel()
        app = self.open(model=model)
        seed_demo(app)
        pending = app.submit()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(app.cancel, pending.context.run_id).result()
        state = app.resume(pending.context.run_id)
        self.assertEqual(state.status, RunStatus.CANCELLED)
        self.assertEqual(model.calls, 0)

    def test_cancel_during_model_response_stops_at_runtime_boundary(self):
        class CancellingModel(LearningDemonstrationModel):
            app = None
            run_id = None

            def respond(self, request):
                self.app.cancel(self.run_id)
                return super().respond(request)

        model = CancellingModel()
        app = self.open(model=model)
        seed_demo(app)
        state = app.submit()
        model.app, model.run_id = app, state.context.run_id
        final = app.resume(model.run_id)
        self.assertEqual(final.status, RunStatus.CANCELLED)
        self.assertEqual(final.tool_call_count, 0)

    def test_identity_and_execution_mode_have_separate_storage(self):
        app, state = self.completed()
        bob = self.open(user_id="bob")
        self.assertNotEqual(app.directory, bob.directory)
        self.assertNotEqual(app.directory, application_directory(self.directory, "alice", live=True))
        with self.assertRaises(KeyError):
            bob.status(state.context.run_id)
        self.assertEqual(bob.memory.recall("bob", "学习"), [])
        self.assertEqual(bob.rag.search("记忆系统"), [])
        with self.assertRaises(ValueError):
            bob.run()

    def test_no_implicit_profile_or_demo_data(self):
        app = self.open()
        self.assertEqual(app.rag.search("学习"), [])
        with self.assertRaisesRegex(ValueError, "尚无学习档案"):
            app.submit()
        self.assertEqual(app.store.list_runs(), [])

    def test_explicit_profile_updates_version_and_is_idempotent(self):
        app = self.open()
        first = app.remember_profile(LearningProfile(("工具调用",)))
        self.assertEqual(first.version_id, app.remember_profile(LearningProfile(("工具调用",))).version_id)
        second = app.remember_profile(LearningProfile(("工具调用", "记忆系统"), 30))
        self.assertEqual(first.memory_id, second.memory_id)
        self.assertNotEqual(first.version_id, second.version_id)
        self.assertEqual(second.version, 2)

    def test_pending_task_rejects_changed_profile_before_model_call(self):
        model = LearningDemonstrationModel()
        app = self.open(model=model)
        seed_demo(app)
        pending = app.submit()
        app.remember_profile(LearningProfile(("工具调用", "记忆系统")))
        with self.assertRaisesRegex(ValueError, "档案已变更"):
            app.resume(pending.context.run_id)
        self.assertEqual(model.calls, 0)

    def test_daily_minutes_come_from_confirmed_profile(self):
        app = self.open()
        seed_demo(app)
        app.remember_profile(LearningProfile(("工具调用",), 30))
        state = app.run()
        self.assertEqual(state.status, RunStatus.COMPLETED)
        self.assertTrue(all(sum(item["minutes"] for item in day["activities"]) == 30
                            for day in json.loads(state.final_answer)["days"]))

    def test_missing_knowledge_cannot_complete(self):
        app = self.open()
        app.remember_profile(LearningProfile(("工具调用",)))
        state = app.run(limits=RunLimits(max_fixes=1))
        self.assertNotEqual(state.status, RunStatus.COMPLETED)
        self.assertIsNone(state.final_answer)

    def test_all_topics_completed_waits_for_user(self):
        from full_agent.application.demo import TOPICS
        app = self.open()
        seed_demo(app)
        app.remember_profile(LearningProfile(TOPICS))
        state = app.run()
        self.assertEqual(state.status, RunStatus.WAITING_USER)
        self.assertIsNone(state.final_answer)

    def test_forged_references_time_progress_and_structure_are_rejected(self):
        app, state = self.completed()
        original = json.loads(state.final_answer)
        def change_time(data):
            data["days"][0]["activities"][0]["minutes"] += 1
        def change_profile(data):
            data["profile_ref"]["version_id"] = "fake"
        def change_quote(data):
            data["days"][0]["citations"][0]["quote"] = "这段原文并不存在于实际知识片段里面"
        def change_chunk(data):
            data["days"][0]["citations"][0]["chunk_id"] = "fake"
        def change_version(data):
            data["days"][0]["citations"][0]["version_id"] = "fake"
        def repeat_day(data):
            data["days"][1]["day"] = 1
        def learned_topic(data):
            data["days"][0]["topic"] = "工具调用"
        def blank_topic(data):
            data["days"][0]["topic"] = " "
        def unsupported_topic(data):
            data["days"][0]["topic"] = "量子计算"
        for mutation in (change_time, change_profile, change_quote, change_chunk, change_version,
                         repeat_day, learned_topic, blank_topic, unsupported_topic):
            with self.subTest(mutation=mutation.__name__):
                data = deepcopy(original)
                mutation(data)
                with self.assertRaises(ValueError):
                    validate_learning_plan(json.dumps(data), state.task, state.results.values(), app.rag)
        with self.assertRaises(ValueError):
            validate_learning_plan(state.final_answer, state.task, [StepResult(state.final_answer)], app.rag)

    def test_deleted_or_updated_documents_invalidate_citations(self):
        app, state = self.completed()
        citation = json.loads(state.final_answer)["days"][0]["citations"][0]
        item = app.rag.get_chunk(citation["chunk_id"])
        app.rag.remove_document(item.document_id)
        with self.assertRaises(Exception):
            validate_learning_plan(state.final_answer, state.task, state.results.values(), app.rag)

    def test_unrelated_results_cannot_supply_step_evidence(self):
        app, state = self.completed()
        detached = PlanStep("detached", "生成学习计划", ["learning_step_valid"])
        plan = Plan(state.task.goal, steps=[state.plan.steps[0], detached])
        report = app.services.verification.verify_step(state.task, plan, detached,
            StepResult(state.final_answer), {"research": state.results["research"]})
        self.assertFalse(report.passed)
        self.assertIn("依赖步骤", report.checks[0].detail)

    def test_multiple_final_outputs_cannot_bypass_task_verification(self):
        app, state = self.completed()
        extra = PlanStep("extra", "额外产物", ["learning_step_valid"])
        plan = deepcopy(state.plan)
        plan.steps.append(extra)
        results = {**state.results, "extra": StepResult(state.final_answer)}
        report = app.services.verification.verify_task(state.task, plan, results)
        self.assertFalse(report.passed)
        self.assertIn("唯一最终步骤", report.checks[0].detail)

    def test_tool_budget_is_checked_inside_multiple_call_response(self):
        app = self.open()
        seed_demo(app)
        state = app.run(limits=RunLimits(max_tool_calls=1))
        self.assertEqual(state.status, RunStatus.EXHAUSTED)
        self.assertEqual(state.tool_call_count, 1)

    def test_shell_request_is_denied(self):
        class ShellModel(LearningDemonstrationModel):
            def respond(self, request):
                response = super().respond(request)
                for item in response.output:
                    if item.get("type") == "function_call" and item["name"] == "search_knowledge":
                        item["name"] = "shell"
                        item["arguments"] = json.dumps({"command": "touch /tmp/application-forbidden"})
                return response
        app = self.open(model=ShellModel())
        seed_demo(app)
        state = app.run(limits=RunLimits(max_fixes=0))
        self.assertNotEqual(state.status, RunStatus.COMPLETED)
        self.assertTrue(state.executed_calls)
        self.assertTrue(all(not tool.result.success and tool.result.error_code == "STEP_TOOL_NOT_ALLOWED"
                            for tool in state.executed_calls.values()))

    def test_offline_does_not_read_api_configuration(self):
        with patch("full_agent.application.factory.load_config", side_effect=AssertionError("不应读配置")):
            app = self.open(config_path=self.directory / "does-not-exist.json")
            seed_demo(app)
            self.assertEqual(app.run().status, RunStatus.COMPLETED)

    def test_live_assembly_uses_configuration_without_making_remote_requests(self):
        config = self.directory / "config.json"
        config.write_text(json.dumps({"model": "test-model", "base_url": "https://example.invalid/v1",
            "key": "xxx", "context": {"window_tokens": 40000, "output_reserve": 4000, "safety_margin": 1000}}))
        app = self.open(live=True, config_path=config, model=LearningDemonstrationModel())
        seed_demo(app)
        state = app.run()
        self.assertEqual(state.status, RunStatus.COMPLETED)
        self.assertEqual(task_contract(state.task)["mode"], "live")
        self.assertEqual(app.services.context_config.window_tokens, 40000)

    def test_cli_status_and_cancel_do_not_initialize_model_or_rag(self):
        from full_agent.application.cli import add_commands, execute
        import argparse
        app = self.open()
        seed_demo(app)
        pending = app.submit()
        parser = argparse.ArgumentParser()
        add_commands(parser)
        for command in ("status", "cancel"):
            args = parser.parse_args([command, pending.context.run_id, "--data-dir", str(self.directory),
                                      "--user-id", "alice", "--config", "/nonexistent", "--semantic"])
            with patch("full_agent.application.factory.create_application", side_effect=AssertionError()), redirect_stdout(StringIO()):
                self.assertEqual(execute(args), 0)
        self.assertTrue(app.store.is_cancel_requested(pending.context.run_id))

    def test_root_status_entry_remains_standard_library_only(self):
        completed = subprocess.run([sys.executable, "-S", "-m", "full_agent"],
                                   capture_output=True, text=True, check=True)
        self.assertIn("完整单 Agent 场景", completed.stdout)

    def test_cross_thread_execution_is_explicitly_rejected(self):
        app = self.open()
        seed_demo(app)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.assertRaisesRegex(RuntimeError, "创建应用的线程"):
                pool.submit(app.run).result()

    def test_invalid_profile_is_rejected(self):
        for args in (("字符串不是列表", 60), (("",), 60), (("RAG", "rag"), 60), ((), True), ((), 0)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                LearningProfile(*args)


if __name__ == "__main__":
    unittest.main()
