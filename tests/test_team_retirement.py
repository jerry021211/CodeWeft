"""Host behavior with real legacy records and both legacy flags still enabled."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from codeagent.legacy.teams.supervisor import TeamSupervisor
from codeagent.web.api import create_app
from codeagent.web.scheduler import RunScheduler
from codeagent.web.storage import SQLiteRepository, StorageConflictError

try:
    from fastapi.testclient import TestClient
except ImportError:
    TestClient = None


class TeamRetirementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "state.db"
        self.repo = SQLiteRepository(self.path)
        self.addCleanup(self.repo.close)
        self.chat = self.repo.create_conversation(workspace=self.root)
        self.run = self.repo.create_run(self.chat.id, status="completed")
        self.team = self.repo.create_team_run(
            conversation_id=self.chat.id, root_run_id=self.run.id,
            task_list_id=self.chat.active_task_list_id, base_commit="a" * 40,
        )
        self.scheduler = RunScheduler(self.repo, SimpleNamespace())
        self.addCleanup(self.scheduler.stop)

    def plan(self, payload, target="team"):
        chat = self.repo.create_conversation(workspace=self.root)
        run = self.repo.create_run(chat.id, status="completed")
        self.repo.set_planning_mode(chat.id, "planning", target)
        return self.repo.save_planning_revision(
            chat.id, run_id=run.id, title="Legacy plan", markdown="Inspect",
            payload=payload, submit=True,
        )

    def test_reopen_twice_preserves_team_and_still_interrupts_ordinary_runs(self):
        sessions = self.repo.list_agent_sessions(self.team.id)
        self.assertTrue(sessions)
        ordinary = self.repo.create_conversation(workspace=self.root)
        run = self.repo.create_run(ordinary.id, status="running")
        for _ in range(2):
            with SQLiteRepository(self.path) as repo:
                self.assertEqual(repo.get_team_run(self.team.id), self.team)
                self.assertEqual(repo.list_agent_sessions(self.team.id), sessions)
                self.assertEqual(repo.list_task_attempts(self.team.id), [])
                self.assertEqual(repo.get_run(run.id).status, "interrupted")

    def test_no_implicit_or_explicit_team_admission(self):
        ordinary = self.repo.create_conversation(workspace=self.root)
        before = self.repo.list_runs()
        with self.assertRaisesRegex(ValueError, "旧版 Team"):
            self.scheduler.submit(ordinary.id, "new", use_team=True)
        with self.assertRaisesRegex(StorageConflictError, "旧版 Team"):
            self.scheduler.submit(self.chat.id, "resume")
        self.repo.set_planning_mode(ordinary.id, "planning", "team")
        with self.assertRaisesRegex(StorageConflictError, "旧版 Team"):
            self.scheduler.submit(ordinary.id, "continue")
        self.assertEqual(self.repo.list_runs(), before)
        self.assertEqual(self.repo.list_messages(ordinary.id), [])

    def test_recovery_skips_team_receipts_without_blocking_single_plans(self):
        plans = [
            self.plan({"target": "team"}),
            self.plan({"existing_team_id": self.team.id}, "single"),
            self.plan({"target": "single"}, "single"),
        ]
        for plan in plans:
            self.repo.decide_planning_revision(plan["id"], plan["content_hash"], "approve")
        self.repo.update_plan_execution(plans[1]["id"], status="starting")
        before = [self.repo.get_planning_revision(p["id"]) for p in plans]
        with patch.object(self.scheduler, "_launch_plan") as launch:
            self.scheduler.recover_plan_launches()
            launch.assert_called_once_with(before[-1])
        for plan in before[:-1]:
            with self.assertRaises(StorageConflictError):
                self.scheduler.decide_plan(plan["id"], plan["content_hash"], "approve")
            self.assertEqual(self.repo.get_planning_revision(plan["id"]), plan)

    def test_supervisor_cannot_start_a_background_loop(self):
        supervisor = TeamSupervisor(self.repo, Mock(), enabled=True, write_enabled=True)
        self.addCleanup(supervisor.stop)
        with patch("codeagent.legacy.teams.supervisor.threading.Thread") as thread:
            supervisor.start()
            thread.assert_not_called()

    @unittest.skipIf(TestClient is None, "FastAPI test dependencies unavailable")
    def test_host_keeps_history_and_rejects_writes_before_any_side_effects(self):
        supervisor = Mock()
        env = SimpleNamespace(model_id="test", team_runtime_enabled=True,
                              team_write_enabled=True, data_dir=self.root)
        plan = self.plan({"target": "team"})
        sessions = self.repo.list_agent_sessions(self.team.id)
        app = create_app(repository=self.repo, workspace=self.root, scheduler=self.scheduler,
                         env=env, team_supervisor=supervisor, static_dir=self.root / "missing")
        with TestClient(app) as client:
            features = client.get("/api/runtime-config").json()["features"]
            self.assertFalse(features["agent_team"])
            self.assertFalse(features["agent_team_write"])
            self.assertTrue(features["agent_team_history"])
            url = f"/api/teams/{self.team.id}"
            self.assertTrue(client.get(url).json()["history_only"])
            self.assertEqual(client.get("/api/teams").json()[0]["team"]["id"], self.team.id)
            self.assertEqual(client.get(url + "/changes").status_code, 200)
            chat = f"/api/conversations/{plan['conversation_id']}"
            for route, body in [
                ("/api/teams", dict(rootRunId=self.run.id, taskListId=self.chat.active_task_list_id,
                                    baseCommit="a" * 40, plan={})),
                (url + "/resume", dict(reason="retry", commandId="resume")),
                (url + "/worktrees/test/disposition", dict(action="cleanup", commandId="cleanup")),
                (chat + "/runs", dict(content="new", useTeam=True)),
                (chat + "/runs", dict(content="continue")),
                (chat + f"/plans/{plan['id']}/decision", dict(contentHash=plan["content_hash"], decision="approve")),
                (chat + "/plans/exit", {}),
            ]:
                with self.subTest(route=route):
                    response = client.post(route, json=body)
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertIn("旧版 Team", response.json()["detail"])
        self.assertEqual(supervisor.mock_calls, [])
        self.assertEqual(self.repo.list_team_runs(), [self.team])
        self.assertEqual(self.repo.list_agent_sessions(self.team.id), sessions)
        self.assertEqual(self.repo.get_planning_revision(plan["id"]), plan)
        self.assertFalse((self.root / ".git").exists())
