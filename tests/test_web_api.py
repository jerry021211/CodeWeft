from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

try:
    from fastapi.testclient import TestClient
    from starlette.responses import StreamingResponse
except ImportError:  # pragma: no cover - optional dependency in core-only installs
    TestClient = None  # type: ignore[assignment,misc]
    StreamingResponse = None  # type: ignore[assignment,misc]

from codeagent.events import RunEvent
from codeagent.web.api import create_app
from codeagent.web.storage import SQLiteRepository
from codeagent.tools.web_search import WebSearchConfig


class FakeScheduler:
    def __init__(self, repository: SQLiteRepository) -> None:
        self.repository = repository
        self.started = False
        self.stopped = False
        self.submissions: list[tuple[str, str, bool]] = []
        self.mcp_reloads: list[str] = []
        self.read_only_choices: list[bool] = []
        self.web_search_choices: list[bool | None] = []

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def submit(self, conversation_id: str, content: str, *, use_team: bool = False, read_only: bool = False, web_search_enabled: bool | None = None):
        self.web_search_choices.append(web_search_enabled)
        self.read_only_choices.append(read_only)
        self.submissions.append((conversation_id, content, use_team))
        run = self.repository.create_run(conversation_id)
        self.repository.create_message(
            conversation_id,
            role="user",
            content=content,
            run_id=run.id,
        )
        return run

    def cancel(self, run_id: str):
        return self.repository.request_run_cancel(run_id)

    def resolve_approval(self, run_id: str, approval_id: str, decision: str):
        approval = self.repository.get_approval(approval_id)
        if approval is None or approval.run_id != run_id:
            raise LookupError(approval_id)
        return self.repository.resolve_approval(approval_id, decision)

    def list_pending_approvals(self, conversation_id: str):
        return self.repository.list_approvals(conversation_id=conversation_id, status="pending")

    def reload_mcp(self, workspace: str) -> bool:
        self.mcp_reloads.append(workspace)
        return True


@unittest.skipIf(TestClient is None, "FastAPI test dependencies are not installed")
class WebApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp_dir.name)
        self.repository = SQLiteRepository(
            self.workspace / "state.db",
            recover_incomplete=False,
        )
        self.scheduler = FakeScheduler(self.repository)
        self.env = SimpleNamespace(
            data_dir=self.workspace / 'runtime-data',
            model_id="test-model",
            max_tokens=4096,
            max_iterations=12,
        )
        self.app = create_app(
            repository=self.repository,
            scheduler=self.scheduler,
            workspace=self.workspace,
            env=self.env,
            static_dir=self.workspace / "missing-dist",
        )
        self.client_context = TestClient(self.app)
        self.client = self.client_context.__enter__()
        # Seed the process-bound CSRF cookie before mutation requests.
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)

    def tearDown(self) -> None:
        self.client_context.__exit__(None, None, None)
        self.repository.close()
        self.temp_dir.cleanup()

    def test_fork_endpoint_preserves_source_and_returns_retry_options(self) -> None:
        source = self.repository.create_conversation(workspace=self.workspace)
        run = self.repository.create_run(source.id, status="completed", metadata={"read_only": True})
        self.repository.create_message(source.id, role="user", content="question", run_id=run.id)
        reply = self.repository.create_message(source.id, role="assistant", content="answer", run_id=run.id)
        self.repository.save_checkpoint(run.id, messages=[{"role": "user", "content": "question"},
            {"role": "assistant", "content": "answer"}], todos=[], context={})
        url = f"/api/conversations/{source.id}/fork"
        response = self.client.post(url, json={"message_id": reply.id})
        self.assertEqual(response.status_code, 201, response.text)
        fork_id = response.json()["conversation"]["id"]
        self.assertEqual(len(self.client.get(f"/api/conversations/{fork_id}/messages").json()), 2)
        response = self.client.post(url, json={"message_id": reply.id, "regenerate": True})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertTrue(response.json()["retry"]["readOnly"])
        self.assertEqual(response.json()["retry"]["content"], "question")
        self.assertEqual(self.scheduler.submissions, [])
        self.assertEqual(len(self.repository.list_messages(source.id)), 2)
        self.assertEqual(self.client.post(url, json={"message_id": "missing"}).status_code, 404)
        self.assertEqual(self.client.post(url, json={"message_id": reply.id, "unexpected": True}).status_code, 422)

    def test_pending_cancellation_is_visible_in_run_activity_and_conversation(self) -> None:
        conversation = self.repository.create_conversation(workspace=self.workspace)
        run = self.repository.create_run(conversation.id)
        self.repository.start_run(run.id)
        response = self.client.post(f"/api/runs/{run.id}/cancel")
        self.assertEqual(response.json()["status"], "cancelling")
        self.assertEqual(self.client.get(f"/api/runs/{run.id}").json()["status"], "cancelling")
        self.assertEqual(self.client.get(f"/api/runs/{run.id}/activity").json()["status"], "cancelling")
        conversations = self.client.get("/api/conversations").json()
        self.assertEqual(next(c for c in conversations if c["id"] == conversation.id)["run_status"], "cancelling")
        self.repository.update_run_status(run.id, "cancelled")
        self.assertEqual(self.client.get(f"/api/runs/{run.id}").json()["status"], "cancelled")

    def test_collaboration_status_repairs_truncated_history_without_rerunning(self):
        from codeagent.multiagent.executions import ExecutionRepository
        from codeagent.events import EventEmitter
        conversation = self.repository.create_conversation(workspace=self.workspace)
        other = self.repository.create_conversation(workspace=self.workspace)
        task_list = self.repository.ensure_conversation_task_list(conversation.id)
        task = self.repository.create_task(task_list.id, subject='A', description='完整需求' * 20000,
            metadata={'execution': {'profile': 'implement', 'files': ['a.py']}})
        executions = ExecutionRepository(self.repository)
        value = executions.create(conversation.id, self.workspace, 'goal', [task.task.id])
        def complete(record):
            record['status'] = 'completed'
            record['records'][task.task.id].update(status='accepted', summary='完整报告' * 20000 + ' report-END very-secret-value')
            record['checks'] = [dict(task_id=task.task.id, status='passed', command='python test.py', output='日志' * 50000 + ' log-END')]
        value = executions.change(value['id'], complete)
        run = self.repository.create_run(conversation.id)
        # Old truncated event stays untouched. Current status comes from the journal.
        broken = self.repository.append_event(RunEvent(type='collaboration.snapshot', run_id=run.id,
            payload={'truncated': True, 'preview': 'old incomplete message'}))
        url = f'/api/conversations/{conversation.id}/collaborations'
        before_revision = value['revision']
        with patch.dict('os.environ', {'TEST_API_KEY': 'very-secret-value'}):
            summaries = self.client.get(url).json()
            details = self.client.get(f"{url}/{value['id']}/members/{task.task.id}").json()
        self.assertEqual(summaries[0]['status'], 'completed')
        self.assertEqual(summaries[0]['records'][task.task.id]['status'], 'accepted')
        self.assertLess(len(json.dumps(summaries).encode()), 32768)
        self.assertTrue(details['checks'][0]['output'].endswith('log-END'))
        self.assertIn('report-END', details['record']['summary'])
        self.assertNotIn('very-secret-value', details['record']['summary'])
        self.assertEqual(self.client.get(f'/api/conversations/{other.id}/collaborations').json(), [])
        self.assertNotEqual(self.client.get(f"/api/conversations/{other.id}/collaborations/{value['id']}/members/{task.task.id}").status_code, 200)
        self.assertEqual(executions.get(value['id'])['revision'], before_revision)
        self.assertEqual(self.repository.get_event(broken.id).payload, broken.payload)
        self.assertEqual(self.scheduler.submissions, [])
        # The same large event can pass through emitter AND storage without losing state.
        small = EventEmitter().emit('collaboration.snapshot', executions.public(value))
        persisted = self.repository.append_event(RunEvent(type=small.type, run_id=run.id, payload=small.payload))
        self.assertEqual(persisted.payload['status'], 'completed')
        self.assertEqual(persisted.payload['revision'], before_revision)

    def test_resource_maintenance_is_scoped_terminal_only_and_explicit(self):
        from codeagent.multiagent.executions import ExecutionRepository
        conversation = self.repository.create_conversation(workspace=self.workspace)
        other = self.repository.create_conversation(workspace=self.workspace)
        tl = self.repository.ensure_conversation_task_list(conversation.id)
        task = self.repository.create_task(tl.id, subject='a', description='a')
        executions = ExecutionRepository(self.repository)
        value = executions.create(conversation.id, self.workspace, 'goal', [task.task.id])
        suffix = f"/collaborations/{value['id']}/resources"
        url = f'/api/conversations/{conversation.id}{suffix}'
        executions.change(value['id'], lambda r: (r.update(status='running'), r['records'][task.task.id].update(status='running', activity='permission_waiting')))
        detail = self.client.get(f"/api/conversations/{conversation.id}/collaborations/{value['id']}/members/{task.task.id}").json()
        self.assertIn('审批卡片', detail['record']['reason'])
        self.assertFalse(self.client.get(url).json()['can_archive'])
        self.assertNotEqual(self.client.post(url + '/archive?retention_days=0').status_code, 200)
        self.assertNotEqual(self.client.get(f'/api/conversations/{other.id}{suffix}').status_code, 200)
        self.assertNotEqual(self.client.post(f'/api/conversations/{other.id}{suffix}/archive?retention_days=0').status_code, 200)
        executions.change(value['id'], lambda r: r.update(status='closed'))
        self.assertTrue(self.client.get(url).json()['can_archive'])
        self.assertNotEqual(self.client.post(url + '/archive').status_code, 200)  # Default retention: 30 days.
        response = self.client.post(url + '/archive?retention_days=0')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(Path(response.json()['archive']['path']).exists())
        self.assertEqual(self.client.post(url + '/archive?retention_days=0').json(), response.json())

    def test_personal_todo_snapshots_include_clears_and_are_conversation_scoped(self):
        conversation = self.repository.create_conversation(workspace=self.workspace)
        other = self.repository.create_conversation(workspace=self.workspace)
        run = self.repository.create_run(conversation.id)
        url = f"/api/conversations/{conversation.id}/todos"
        self.assertEqual(self.client.get(url).json(), [])
        for todos in ([{"content": "Verify", "status": "in_progress"}], []):
            self.repository.append_event(RunEvent(type="todo.updated",
                conversation_id=conversation.id, run_id=run.id, agent_id="agent_root",
                payload={"owner_id": "agent_root", "todos": todos}))
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()[0]["todos"], todos)
        self.assertEqual(response.json()[0]["revision"], 2)
        self.repository.update_run_status(run.id, "cancelled")
        stopped = self.client.get(url).json()[0]
        self.assertEqual(stopped["run_status"], "cancelled")
        self.assertEqual(stopped["revision"], 2)
        self.assertEqual(self.client.get(f"/api/conversations/{other.id}/todos").json(), [])
        self.assertEqual(self.client.get("/api/conversations/missing/todos").status_code, 404)

    def test_user_question_answer_contract(self) -> None:
        conversation = self.repository.create_conversation(workspace=self.workspace)
        run = self.repository.create_run(conversation.id)
        self.repository.start_run(run.id)
        question = self.repository.create_user_question(run.id, "格式？", ["CSV", "JSON"])
        url = f"/api/runs/{run.id}/questions/{question['id']}/answer"
        self.assertEqual(self.client.get(f"/api/runs/{run.id}/questions").json(), [question])
        self.assertEqual(self.client.post(url, json={"answer": " "}).status_code, 422)
        self.assertEqual(self.client.post(url, json={"answer": "x" * 20001}).status_code, 422)
        self.assertEqual(self.client.post(url, json={"answer": "JSON"}).status_code, 200)
        self.assertEqual(self.client.post(url, json={"answer": "JSON"}).status_code, 200)
        self.assertEqual(self.client.post(url, json={"answer": "CSV"}).status_code, 409)
        self.assertEqual(self.client.post(f"/api/runs/wrong/questions/{question['id']}/answer", json={"answer": "JSON"}).status_code, 404)
        pending = self.repository.create_user_question(run.id, "文件名？", [])
        self.repository.request_run_cancel(run.id)
        self.assertEqual(self.client.post(f"/api/runs/{run.id}/questions/{pending['id']}/answer", json={"answer": "out.json"}).status_code, 409)

    def test_web_search_configuration_and_run_override(self):
        conversation = self.repository.create_conversation(workspace=self.workspace)
        url = f"/api/conversations/{conversation.id}/runs"
        response = self.client.post(url, json={"content": "search", "webSearch": True})
        self.assertEqual(response.status_code, 422)
        self.assertIn("TAVILY_API_KEY", response.json()["detail"])
        self.assertEqual(self.scheduler.submissions, [])
        self.env.web_search_config = WebSearchConfig(enabled=True, api_key="never-expose-this")
        config = self.client.get("/api/runtime-config")
        self.assertTrue(config.json()["features"]["web_search"])
        self.assertTrue(config.json()["features"]["web_search_default"])
        self.assertNotIn("never-expose-this", config.text)
        for choice in (False, True, None):
            conversation = self.repository.create_conversation(workspace=self.workspace)
            body = {"content": "search", "mode": "discuss"}
            if choice is not None:
                body["webSearch"] = choice
            response = self.client.post(f"/api/conversations/{conversation.id}/runs", json=body)
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(self.scheduler.web_search_choices[-1], choice if choice is not None else True)

    def test_approvals_follow_conversation_after_planning_run_finishes(self):
        conversation = self.repository.create_conversation(workspace=self.workspace)
        planning = self.repository.create_run(conversation.id, status="completed")
        latest = self.repository.create_run(conversation.id)
        other = self.repository.create_conversation(workspace=self.workspace)
        other_run = self.repository.create_run(other.id)
        def approval(run):
            return self.repository.create_approval(run.id, tool_name="bash", tool_input={"command": "remove"}, reason="confirm")
        old = approval(planning)
        self.repository.expire_pending_approvals(approval_id=old.id)
        worker = approval(planning)
        lead = approval(latest)
        approval(other_run)
        url = f"/api/conversations/{conversation.id}/approvals"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual({item["id"] for item in response.json()}, {worker.id, lead.id})
        self.assertEqual(next(item for item in response.json() if item["id"] == worker.id)["run_id"], planning.id)
        self.client.post(f"/api/runs/{planning.id}/approvals/{worker.id}", json={"decision": "allow"})
        self.assertEqual([item["id"] for item in self.client.get(url).json()], [lead.id])
        history = self.client.get(url + "?include_resolved=true").json()
        self.assertEqual({item["id"]: item["status"] for item in history}, {old.id: "expired", worker.id: "allowed", lead.id: "pending"})
        self.assertEqual(self.client.get('/api/conversations/missing/approvals').status_code, 404)

    def test_activity_history_is_paginated_without_text_delta_replay(self):
        conversation = self.repository.create_conversation(workspace=self.workspace)
        run = self.repository.create_run(conversation.id)
        other_conversation = self.repository.create_conversation(workspace=self.workspace)
        other = self.repository.create_run(other_conversation.id)
        for kind in ["tool.requested", "model.text_delta", "tool.completed", "model.text_delta", "tool.interrupted"]:
            self.repository.append_event(RunEvent(type=kind, run_id=run.id, conversation_id=conversation.id, payload={"tool_use_id": "one"}))
        self.repository.append_event(RunEvent(type="tool.started", run_id=other.id))
        self.repository.update_run_status(run.id, "cancelled")
        first = self.client.get(f"/api/runs/{run.id}/activity?limit=2")
        self.assertEqual(first.status_code, 200)
        body = first.json()
        self.assertEqual(body["status"], "cancelled")
        self.assertEqual([event["type"] for event in body["events"]], ["tool.requested", "tool.completed"])
        second = self.client.get(f"/api/runs/{run.id}/activity?after={body['next_after']}&limit=2").json()
        self.assertEqual([event["type"] for event in second["events"]], ["tool.interrupted"])
        self.assertIsNone(second["next_after"])
        self.assertEqual(self.client.get("/api/runs/missing/activity").status_code, 404)

    def test_lifespan_health_and_runtime_config(self) -> None:
        self.assertTrue(self.scheduler.started)
        health = self.client.get("/healthz")
        self.assertEqual(health.json(), {"status": "ok", "database": "ok"})

        response = self.client.get("/api/runtime-config")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["model"], "test-model")
        self.assertEqual(body["workspace"], str(self.workspace.resolve()))
        self.assertEqual(body["max_tokens"], 4096)
        self.assertEqual(body["max_iterations"], 200)
        self.assertTrue(body["features"]["sse"])
        self.assertFalse(body["features"]["agent_team"])
        history = self.client.get("/api/teams")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json(), [])

    def test_discuss_mode_api_and_team_conflict(self) -> None:
        conversation = self.repository.create_conversation(title="Discuss", workspace=str(self.workspace))
        url = f"/api/conversations/{conversation.id}/runs"
        response = self.client.post(url, json={"content": "inspect", "mode": "discuss"})
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.scheduler.read_only_choices, [True])
        conflict = self.client.post(url, json={"content": "inspect", "mode": "discuss", "useTeam": True})
        self.assertEqual(conflict.status_code, 409)
        invalid = self.client.post(url, json={"content": "inspect", "mode": "unsafe"})
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(len(self.scheduler.submissions), 1)

    def test_read_only_permission_api_and_legacy_conflicts(self) -> None:
        conversation = self.repository.create_conversation(title="Permissions", workspace=str(self.workspace))
        url = f"/api/conversations/{conversation.id}/runs"
        for value in (True, False):
            response = self.client.post(url, json={"content": "inspect", "readOnly": value})
            self.assertEqual(response.status_code, 202)
            self.repository.update_run_status(response.json()["run_id"], "completed")
        self.assertEqual(self.scheduler.read_only_choices, [True, False])
        for body in (
            {"mode": "discuss", "readOnly": False},
            {"mode": []},
            {"mode": {}},
        ):
            response = self.client.post(url, json={"content": "inspect", **body})
            self.assertEqual(response.status_code, 422)
        response = self.client.post(url, json={"content": "inspect", "readOnly": True, "useTeam": True})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(len(self.scheduler.submissions), 2)

    def test_task_event_endpoint_returns_sse_stream(self) -> None:
        created = self.client.post(
            "/api/conversations",
            json={"title": "Task stream", "workspace": str(self.workspace)},
        ).json()
        route = next(
            route
            for route in self.app.routes
            if getattr(route, "path", "") == "/api/task-lists/{task_list_id}/events"
        )

        response = asyncio.run(
            route.endpoint(
                request=SimpleNamespace(),
                task_list_id=created["active_task_list_id"],
                after=0,
                last_event_id=None,
            )
        )

        self.assertIsInstance(response, StreamingResponse)
        self.assertEqual(response.media_type, "text/event-stream")

    def test_conversation_crud_and_message_contract(self) -> None:
        created = self.client.post(
            "/api/conversations",
            json={"title": "Transport test", "workspace": str(self.workspace)},
        )
        self.assertEqual(created.status_code, 201)
        conversation_id = created.json()["id"]
        self.assertEqual(created.json()["workspace"], str(self.workspace.resolve()))

        workspaces = self.client.get(
            "/api/workspaces", params={"path": str(self.workspace)}
        )
        self.assertEqual(workspaces.status_code, 200)
        self.assertEqual(workspaces.json()["current"], str(self.workspace.resolve()))

        rejected = self.client.post(
            "/api/conversations",
            json={"title": "Missing", "workspace": str(self.workspace / "missing")},
        )
        self.assertEqual(rejected.status_code, 422)

        renamed = self.client.patch(
            f"/api/conversations/{conversation_id}",
            json={"title": "Renamed"},
        )
        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.json()["title"], "Renamed")

        run = self.client.post(
            f"/api/conversations/{conversation_id}/runs",
            json={"content": "Implement the feature"},
        )
        self.assertEqual(run.status_code, 202)
        self.assertEqual(run.json()["status"], "queued")
        self.assertEqual(
            self.scheduler.submissions[-1],
            (conversation_id, "Implement the feature", False),
        )

        team_disabled = self.client.post(
            f"/api/conversations/{conversation_id}/runs",
            json={"content": "Use a team", "useTeam": True},
        )
        self.assertEqual(team_disabled.status_code, 409)

        messages = self.client.get(
            f"/api/conversations/{conversation_id}/messages"
        )
        self.assertEqual(messages.json()[0]["content"], "Implement the feature")

        listing = self.client.get("/api/conversations")
        item = listing.json()[0]
        self.assertEqual(item["last_message"], "Implement the feature")
        self.assertEqual(item["active_run_id"], run.json()["run_id"])
        self.assertEqual(item["run_status"], "queued")

        archived = self.client.patch(
            f"/api/conversations/{conversation_id}", json={"archived": True}
        )
        self.assertIsNotNone(archived.json()["archived_at"])
        self.assertEqual(self.client.get("/api/conversations").json(), [])
        self.assertEqual(
            len(self.client.get("/api/conversations?archived=true").json()), 1
        )

    def test_archived_conversations_paginate_and_restore_with_history(self) -> None:
        first = self.repository.create_conversation(title="Archived first", workspace=str(self.workspace))
        second = self.repository.create_conversation(title="Archived second", workspace=str(self.workspace))
        active = self.repository.create_conversation(title="Active", workspace=str(self.workspace))
        message = self.repository.create_message(first.id, role="user", content="Keep this history")
        for conversation in (first, second):
            response = self.client.patch(f"/api/conversations/{conversation.id}", json={"archived": True})
            self.assertEqual(response.status_code, 200)
        url = "/api/conversations?archived_only=true&limit=1"
        page_one = self.client.get(url).json()
        page_two = self.client.get(url + "&offset=1").json()
        self.assertEqual({page_one[0]["id"], page_two[0]["id"]}, {first.id, second.id})
        self.assertTrue(all(item["archived_at"] for item in page_one + page_two))
        self.assertEqual(self.client.get(url + "&offset=2").json(), [])
        self.assertEqual([item["id"] for item in self.client.get("/api/conversations").json()], [active.id])
        self.assertEqual(len(self.client.get("/api/conversations?archived=true").json()), 3)
        history = self.client.get(f"/api/conversations/{first.id}/messages")
        self.assertEqual(history.json()[0]["id"], message.id)
        restored = self.client.patch(f"/api/conversations/{first.id}", json={"archived": False})
        self.assertEqual(restored.status_code, 200)
        self.assertIsNone(restored.json()["archived_at"])
        self.assertEqual(restored.json()["workspace"], str(self.workspace))
        self.assertEqual({item["id"] for item in self.client.get("/api/conversations").json()}, {first.id, active.id})
        self.assertEqual([item["id"] for item in self.client.get("/api/conversations?archived_only=true").json()], [second.id])
        self.assertEqual(self.client.get(f"/api/conversations/{first.id}/messages").json(), history.json())
        self.assertEqual(self.client.get("/api/conversations?limit=0").status_code, 422)
        self.assertEqual(self.client.get("/api/conversations?offset=-1").status_code, 422)

    def test_delete_conversation_cleans_history_and_preserves_other_conversations(self) -> None:
        conversation = self.repository.create_conversation(workspace=str(self.workspace))
        other = self.repository.create_conversation(workspace=str(self.workspace))
        run = self.repository.create_run(conversation.id)
        message = self.repository.create_message(conversation.id, role="user", content="delete me", run_id=run.id)
        self.repository.append_event(RunEvent(type="run.started", run_id=run.id))
        self.repository.update_run_status(run.id, "completed")
        self.repository.create_task(conversation.active_task_list_id, subject="Private", description="Delete with chat")
        self.repository.update_conversation(conversation.id, archived=True)
        project_file = self.workspace / "keep.txt"
        project_file.write_text("keep", encoding="utf-8")

        url = f"/api/conversations/{conversation.id}"
        deleted = self.client.delete(url)

        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(deleted.content, b"")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertIsNone(self.repository.get_message(message.id))
        self.assertIsNone(self.repository.get_run(run.id))
        self.assertIsNone(self.repository.get_task_list(conversation.active_task_list_id))
        self.assertIsNotNone(self.repository.get_conversation(other.id))
        self.assertIsNotNone(self.repository.get_task_list(other.active_task_list_id))
        self.assertEqual(project_file.read_text(encoding="utf-8"), "keep")
        remaining = self.repository._connection.execute(
            "SELECT COUNT(*) FROM database_changes WHERE scope_id IN (?, ?, ?)",
            (conversation.id, run.id, conversation.active_task_list_id),
        ).fetchone()[0]
        self.assertEqual(remaining, 0)
        self.assertEqual(self.repository._connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_delete_conversation_rejects_active_runs(self) -> None:
        for run_status in ("queued", "running"):
            with self.subTest(status=run_status):
                conversation = self.repository.create_conversation(workspace=str(self.workspace))
                run = self.repository.create_run(conversation.id, status=run_status)
                response = self.client.delete(f"/api/conversations/{conversation.id}")
                self.assertEqual(response.status_code, 409)
                self.assertIn("先停止", response.json()["detail"])
                self.assertIsNotNone(self.repository.get_conversation(conversation.id))
                self.assertEqual(self.repository.get_run(run.id).status, run_status)

    def test_delete_conversation_rejects_active_team_after_root_finishes(self) -> None:
        conversation = self.repository.create_conversation(workspace=str(self.workspace))
        run = self.repository.create_run(conversation.id)
        self.repository.create_team_run(
            conversation_id=conversation.id, root_run_id=run.id,
            task_list_id=conversation.active_task_list_id, base_commit="a" * 40,
        )
        self.repository.update_run_status(run.id, "completed")
        response = self.client.delete(f"/api/conversations/{conversation.id}")
        self.assertEqual(response.status_code, 409)
        self.assertIn("团队", response.json()["detail"])
        self.assertIsNotNone(self.repository.get_conversation(conversation.id))

    def test_disabled_team_cannot_resume_through_normal_chat(self) -> None:
        conversation = self.client.post(
            "/api/conversations",
            json={"title": "Existing team", "workspace": str(self.workspace)},
        ).json()
        root_run = self.repository.create_run(conversation["id"])
        team = self.repository.create_team_run(
            conversation_id=conversation["id"],
            root_run_id=root_run.id,
            task_list_id=conversation["active_task_list_id"],
            base_commit="a" * 40,
            lead_agent_id="disabled_team_lead",
        )
        sessions_before = self.repository.list_agent_sessions(team.id)

        response = self.client.post(
            f"/api/conversations/{conversation['id']}/runs",
            json={"content": "继续", "useTeam": False},
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn("Team 功能已关闭", response.json()["detail"])
        self.assertEqual(self.scheduler.submissions, [])
        self.assertEqual(self.repository.get_team_run(team.id), team)
        self.assertEqual(self.repository.list_agent_sessions(team.id), sessions_before)

        ordinary = self.client.post(
            "/api/conversations",
            json={"title": "Ordinary", "workspace": str(self.workspace)},
        ).json()
        response = self.client.post(
            f"/api/conversations/{ordinary['id']}/runs",
            json={"content": "普通任务"},
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.scheduler.submissions, [(ordinary["id"], "普通任务", False)])

    def test_run_usage_cancel_and_approval(self) -> None:
        conversation = self.repository.create_conversation(title="Run test")
        run = self.scheduler.submit(conversation.id, "hello")
        self.repository.record_model_call(
            run.id,
            model="test-model",
            call_kind="main",
            usage={
                "input_tokens": 11,
                "output_tokens": 7,
                "cache_creation_input_tokens": 3,
                "cache_read_input_tokens": 2,
                "available": True,
            },
        )
        approval = self.repository.create_approval(
            run.id,
            tool_name="bash",
            tool_input={"command": "dangerous"},
            reason="Command requires confirmation",
        )

        fetched = self.client.get(f"/api/runs/{run.id}")
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.json()["token_usage"]["total_tokens"], 23)
        self.assertEqual(fetched.json()["token_usage"]["model"], "test-model")

        decision = self.client.post(
            f"/api/runs/{run.id}/approvals/{approval.id}",
            json={"decision": "allow"},
        )
        self.assertEqual(decision.status_code, 200)
        self.assertEqual(decision.json()["status"], "allowed")
        self.assertEqual(decision.json()["input"], {"command": "dangerous"})

        cancelled = self.client.post(f"/api/runs/{run.id}/cancel")
        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.json()["status"], "cancelled")

    def test_workspace_search_returns_fuzzy_candidates(self) -> None:
        project = self.workspace / "ii-project-00"
        project.mkdir()
        response = self.client.get(
            "/api/workspaces", params={"query": str(self.workspace / "II00")}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["current"], str(self.workspace.resolve()))
        self.assertEqual([entry["path"] for entry in response.json()["entries"]], [str(project.resolve())])
        rejected = self.client.post(
            "/api/conversations", json={"workspace": str(self.workspace / "II00")}
        )
        self.assertEqual(rejected.status_code, 422)

    def test_mcp_config_can_be_managed_for_workspace(self) -> None:
        empty = self.client.get(
            "/api/mcp/servers", params={"workspace": str(self.workspace)}
        )
        self.assertEqual(empty.status_code, 200)
        self.assertEqual(empty.json()["servers"], [])

        created = self.client.post(
            "/api/mcp/servers",
            json={
                "workspace": str(self.workspace),
                "name": "github",
                "transport": "http",
                "url": "https://example.test/mcp",
                "headers": {"Authorization": "Bearer ${GITHUB_PAT}"},
            },
        )
        self.assertEqual(created.status_code, 201)
        self.assertFalse(created.json()["restart_required"])
        self.assertEqual(self.scheduler.mcp_reloads, [str(self.workspace)])
        self.assertEqual(created.json()["servers"][0]["name"], "github")
        self.assertEqual(
            created.json()["servers"][0]["header_keys"], ["Authorization"]
        )
        self.assertNotIn("Bearer", json.dumps(created.json()))

        payload = json.loads((self.workspace / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(
            payload["mcpServers"]["github"]["headers"]["Authorization"],
            "Bearer ${GITHUB_PAT}",
        )

        deleted = self.client.delete(
            "/api/mcp/servers/github", params={"workspace": str(self.workspace)}
        )
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(deleted.json()["servers"], [])

    def test_task_list_and_task_crud(self) -> None:
        created = self.client.post(
            "/api/conversations",
            json={"title": "Task API", "workspace": str(self.workspace)},
        )
        conversation = created.json()
        task_list_id = conversation["active_task_list_id"]
        self.assertTrue(task_list_id)

        task = self.client.post(
            f"/api/task-lists/{task_list_id}/tasks",
            json={"subject": "Build API", "description": "Implement and test it"},
        )
        self.assertEqual(task.status_code, 201)
        self.assertEqual(task.json()["task"]["id"], "1")
        self.assertEqual(
            set(task.json()["task"]),
            {"id", "subject", "description", "activeForm", "owner", "status", "blocks", "blockedBy", "metadata"},
        )

        dependent = self.client.post(
            f"/api/task-lists/{task_list_id}/tasks",
            json={
                "subject": "Integrate API",
                "description": "Integrate after the API is ready",
                "blockedBy": ["1"],
            },
        )
        self.assertEqual(dependent.status_code, 201)
        self.assertEqual(dependent.json()["task"]["blockedBy"], ["1"])

        updated = self.client.patch(
            f"/api/task-lists/{task_list_id}/tasks/1",
            json={"expectedRevision": 1, "status": "in_progress", "owner": "human"},
        )
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["task"]["owner"], "human")

        stale = self.client.patch(
            f"/api/task-lists/{task_list_id}/tasks/1",
            json={"expectedRevision": 1, "subject": "Stale write"},
        )
        self.assertEqual(stale.status_code, 409)

        listing = self.client.get(f"/api/task-lists/{task_list_id}/tasks")
        self.assertEqual(len(listing.json()), 2)
        activity = self.client.get(
            f"/api/task-lists/{task_list_id}/tasks/1/activity"
        )
        self.assertEqual([item["eventType"] for item in activity.json()], ["created", "updated"])

    def test_sse_replays_after_latest_cursor_and_closes_on_terminal(self) -> None:
        conversation = self.repository.create_conversation(title="SSE test")
        run = self.repository.create_run(conversation.id)
        first = self.repository.append_event(
            RunEvent(
                type="run.queued",
                conversation_id=conversation.id,
                run_id=run.id,
                payload={"status": "queued"},
            )
        )
        second = self.repository.append_event(
            RunEvent(
                type="run.cancelled",
                conversation_id=conversation.id,
                run_id=run.id,
                payload={"status": "cancelled"},
            )
        )
        self.repository.update_run_status(run.id, "cancelled")

        response = self.client.get(
            f"/api/runs/{run.id}/events?after=0",
            headers={"Last-Event-ID": str(first.seq)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"].split(";")[0], "text/event-stream")
        self.assertNotIn(f"id: {first.seq}\n", response.text)
        self.assertIn(f"id: {second.seq}\n", response.text)
        self.assertIn("event: run.cancelled", response.text)
        data_line = next(
            line for line in response.text.splitlines() if line.startswith("data: ")
        )
        payload = json.loads(data_line.removeprefix("data: "))
        self.assertEqual(payload["run_id"], run.id)
        self.assertEqual(payload["seq"], second.seq)

        drained = self.client.get(
            f"/api/runs/{run.id}/events?after={second.seq}"
        )
        self.assertEqual(drained.status_code, 200)
        self.assertIn("event: stream.end", drained.text)
        self.assertNotIn("event: run.", drained.text)

    def test_conversation_summary_exposes_waiting_question_and_latest_run(self) -> None:
        conversation = self.repository.create_conversation(workspace=str(self.workspace))
        run = self.repository.create_run(conversation.id)
        self.repository.start_run(run.id)
        question = self.repository.create_user_question(run.id, "format?", ["CSV"])
        response = self.client.get(f"/api/conversations/{conversation.id}").json()
        self.assertEqual(response["latest_run_id"], run.id)
        self.assertTrue(response["waiting_for_answer"])
        self.repository.answer_user_question(run.id, question["id"], "CSV")
        self.repository.update_run_status(run.id, "completed")
        response = self.client.get(f"/api/conversations/{conversation.id}").json()
        self.assertEqual(response["latest_run_id"], run.id)
        self.assertIsNone(response["active_run_id"])
        self.assertFalse(response["waiting_for_answer"])

    def test_sse_drains_multiple_pages_before_end_marker(self) -> None:
        conversation = self.repository.create_conversation()
        run = self.repository.create_run(conversation.id)
        for index in range(505):
            self.repository.append_event(RunEvent(
                type="model.text_delta", run_id=run.id, conversation_id=conversation.id,
                payload={"text": str(index)},
            ))
        self.repository.update_run_status(run.id, "cancelled")
        response = self.client.get(f"/api/runs/{run.id}/events")
        self.assertEqual(response.text.count("event: model.text_delta"), 505)
        self.assertEqual(response.text.count("event: stream.end"), 1)
        self.assertLess(response.text.index("id: 505\n"), response.text.index("event: stream.end"))

    def test_sse_waits_for_final_event_after_terminal_status_was_committed(self) -> None:
        conversation = self.repository.create_conversation()
        run = self.repository.create_run(conversation.id)
        self.repository.start_run(run.id)
        self.repository.update_run_status(run.id, "completed")
        checked, released = threading.Event(), threading.Event()

        def pending(_run_id):
            checked.set()
            return not released.is_set()

        def finish_event():
            if checked.wait(3):
                self.repository.append_event(RunEvent(
                    type="run.completed", run_id=run.id, conversation_id=conversation.id,
                    payload={"status": "completed"},
                ))
            released.set()

        worker = threading.Thread(target=finish_event)
        with patch.object(self.scheduler, "is_run_pending", pending, create=True):
            worker.start()
            try:
                response = self.client.get(f"/api/runs/{run.id}/events")
            finally:
                worker.join(timeout=3)
        self.assertIn("event: run.completed", response.text)
        self.assertIn("event: stream.end", response.text)
        self.assertLess(response.text.index("event: run.completed"), response.text.index("event: stream.end"))

    def test_local_security_and_static_fallback(self) -> None:
        no_cookie_app = create_app(
            repository=self.repository,
            scheduler=self.scheduler,
            workspace=self.workspace,
            static_dir=self.workspace / "missing-dist",
        )
        with TestClient(no_cookie_app) as fresh:
            fresh.cookies.set("codeagent_session", "forged")
            blocked = fresh.post(
                "/api/conversations", json={}
            )
            self.assertEqual(blocked.status_code, 403)

            fresh.get("/api/health")
            bad_origin = fresh.post(
                "/api/conversations",
                json={},
                headers={"Origin": "https://attacker.example"},
            )
            self.assertEqual(bad_origin.status_code, 403)

            bad_host = fresh.get(
                "/api/health", headers={"Host": "attacker.example"}
            )
            self.assertEqual(bad_host.status_code, 400)

        missing = self.client.get("/some/client/route")
        self.assertEqual(missing.status_code, 503)
        self.assertIn("Frontend build not found", missing.json()["detail"])

    def test_spa_serves_assets_and_history_fallback(self) -> None:
        static = self.workspace / "dist"
        assets = static / "assets"
        assets.mkdir(parents=True)
        (static / "index.html").write_text("<main>Cockpit</main>", encoding="utf-8")
        (assets / "app.js").write_text("console.log('ok')", encoding="utf-8")

        app = create_app(
            repository=self.repository,
            scheduler=self.scheduler,
            workspace=self.workspace,
            static_dir=static,
        )
        with TestClient(app) as client:
            index = client.get("/conversation/deep-link")
            self.assertEqual(index.status_code, 200)
            self.assertIn("Cockpit", index.text)
            asset = client.get("/assets/app.js")
            self.assertEqual(asset.status_code, 200)
            self.assertIn("immutable", asset.headers["cache-control"])


if __name__ == "__main__":
    unittest.main()
