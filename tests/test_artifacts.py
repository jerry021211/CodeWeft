from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import quote

try:
    from fastapi.testclient import TestClient
except ImportError:
    TestClient = None

from codeagent.events import EventEmitter, ExecutionContext, RecordingEventSink
from codeagent.tools.workspace import WorkspaceGuard
from codeagent.web.artifacts import RegisterArtifactTool
from codeagent.web.storage import SQLiteRepository


class ArtifactTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.database = self.root / "state.db"
        self.repo = SQLiteRepository(self.database)
        self.addCleanup(self.repo.close)
        self.chat = self.repo.create_conversation(workspace=self.workspace)
        self.run_id = self.repo.create_run(self.chat.id, status="running").id
        emitter = EventEmitter(
            RecordingEventSink(self.repo),
            context=ExecutionContext(conversation_id=self.chat.id, run_id=self.run_id),
        )
        self.tool = RegisterArtifactTool(self.repo, WorkspaceGuard(self.workspace), emitter)

    def test_deduplicates_parallel_registrations_and_records_new_versions(self):
        path = self.workspace / "figure.svg"
        path.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="120"/></svg>')
        with ThreadPoolExecutor(max_workers=4) as workers:
            results = list(workers.map(self.tool.run, [path.name] * 8))
        self.assertEqual(len(set(results)), 1)
        receipt = json.loads(results[0])
        self.assertEqual(receipt["sha256"], sha256(path.read_bytes()).hexdigest())
        self.assertEqual(receipt["size"], path.stat().st_size)
        self.assertEqual(receipt["mime"], "image/svg+xml")
        self.assertNotIn(str(self.workspace), results[0])
        self.assertNotIn("<svg", results[0])
        path.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
        other = json.loads(self.tool.run(str(path)))
        self.assertNotEqual(receipt["id"], other["id"])
        events = self.repo.list_events(self.run_id, activity_only=True)
        self.assertEqual([(e.type, e.payload) for e in events], [
            ("artifact.registered", receipt), ("artifact.registered", other),
        ])

    def test_concurrent_connections_cannot_exceed_run_limit(self):
        other = self.enterContext(SQLiteRepository(self.database, recover_incomplete=False))
        emitter = EventEmitter(RecordingEventSink(other), context=self.tool.emitter.context)
        tool = RegisterArtifactTool(other, self.tool.guard, emitter)
        for name in ("a.txt", "b.txt"):
            (self.workspace / name).write_text(name, encoding="utf-8")
        with patch("codeagent.web.artifacts.MAX_RUN_FILES", 1), ThreadPoolExecutor(max_workers=2) as workers:
            pending = [workers.submit(self.tool.run, "a.txt"), workers.submit(tool.run, "b.txt")]
            self.assertCountEqual([future.result().status for future in pending], ["success", "error"])
        self.assertEqual(len(self.repo.list_events(self.run_id)), 1)

    def test_rejects_invalid_or_external_files_and_inactive_runs(self):
        outside = self.root / "outside.txt"
        outside.write_bytes(b"private")
        (self.workspace / ".env.local").write_bytes(b"secret")
        for file in ("", "../outside.txt", str(outside), ".env.local", "absent.txt", "."):
            with self.subTest(file=file):
                self.assertEqual(self.tool.run(file).status, "error")
        path = self.workspace / "figure.svg"
        for data in (b'<svg xmlns="http://www.w3.org/2000/svg">', b"<html/>",
                     b'<!DOCTYPE svg [<!ENTITY label "test">]><svg xmlns="http://www.w3.org/2000/svg">&label;</svg>'):
            path.write_bytes(data)
            self.assertEqual(self.tool.run(path.name).status, "error")
        path.write_bytes(b"<svg/>")
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', self.tool.run(path.name))
        path.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"/>')
        with patch("codeagent.web.artifacts.MAX_FILE_BYTES", 2):
            self.assertEqual(self.tool.run(path.name).status, "error")
        self.repo.request_run_cancel(self.run_id)
        self.assertEqual(self.tool.run(path.name).status, "error")
        self.assertFalse(self.repo.list_events(self.run_id))

    @unittest.skipUnless(os.name == "nt", "Windows path semantics")
    def test_windows_streams_and_devices_rejected_before_resolution(self):
        with patch.object(WorkspaceGuard, "resolve") as resolve:
            for path in (r"figure.svg:secret", r"\\.\NUL", r"\\example.invalid\share\data"):
                self.assertEqual(self.tool.run(path).status, "error")
            resolve.assert_not_called()

    def test_file_replaced_between_stat_and_open_is_rejected(self):
        path = self.workspace / "notes.txt"
        path.write_bytes(b"public")
        other = self.workspace / "new.txt"
        other.write_bytes(b"secret")
        original = Path.open

        def swap(file, mode):
            other.replace(file)
            return original(file, mode)

        with patch.object(Path, "open", swap):
            self.assertIn("File changed", self.tool.run(path.name))
        self.assertFalse(self.repo.list_events(self.run_id))

    def test_run_permissions_are_rechecked_when_publishing(self):
        path = self.workspace / "notes.txt"
        path.write_bytes(b"private")
        for mode in ("read_only", "plan_mode"):
            self.repo.update_run_status(self.run_id, "running", metadata={mode: True})
            self.assertEqual(self.tool.run(path.name).status, "blocked")
        self.assertFalse(self.repo.list_events(self.run_id))

    def test_symlink_cannot_escape_workspace(self):
        outside = self.root / "outside.txt"
        outside.write_bytes(b"private")
        link = self.workspace / "inside.txt"
        try:
            link.symlink_to(outside)
        except OSError:
            self.skipTest("Symlink creation unavailable")
        self.assertEqual(self.tool.run(link.name).status, "error")
        self.assertFalse(self.repo.list_events(self.run_id))

    def test_delivery_limits_do_not_block_retries_and_journal_failure_rolls_back(self):
        path = self.workspace / "test.txt"
        path.write_bytes(b"first")
        with patch.object(self.repo, "append_event", side_effect=RuntimeError("write failed")):
            with self.assertRaisesRegex(RuntimeError, "persist"):
                self.tool.run(path.name)
        with patch("codeagent.web.artifacts.MAX_RUN_FILES", 1):
            first = self.tool.run(path.name)
            self.assertEqual(first.status, "success")
            self.assertEqual(self.tool.run(path.name), first)
            path.write_bytes(b"second")
            self.assertEqual(self.tool.run(path.name).status, "error")
        with patch("codeagent.web.artifacts.MAX_RUN_BYTES", 10):
            self.assertEqual(self.tool.run(path.name).status, "error")
        self.assertEqual(len(self.repo.list_events(self.run_id)), 1)

    @unittest.skipIf(TestClient is None, "FastAPI test dependencies are not installed")
    def test_downloads_are_immutable_scoped_and_deleted_with_the_conversation(self):
        from codeagent.web.api import create_app

        path = self.workspace / "报告 #1.html"
        content = b"<script>alert(document.cookie)</script>"
        path.write_bytes(content)
        receipt = json.loads(self.tool.run(path.name))
        self.assertEqual(receipt["mime"], "text/html")
        path.unlink()
        self.repo.update_run_status(self.run_id, "completed")
        self.repo.close()
        repo = self.enterContext(SQLiteRepository(self.database))
        other = repo.create_conversation(workspace=self.workspace)
        other_run = repo.create_run(self.chat.id, status="completed")
        app = create_app(workspace=self.workspace, repository=repo,
                         scheduler=SimpleNamespace(start=lambda: None, stop=lambda: None),
                         env=SimpleNamespace(data_dir=self.root / "runtime"))
        with TestClient(app) as client:
            url = f"/api/conversations/{self.chat.id}/runs/{self.run_id}/artifacts/{receipt['id']}"
            response = client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, content)
            self.assertEqual(response.headers["Content-Type"], "application/octet-stream")
            self.assertEqual(response.headers["Content-Disposition"], "attachment; filename*=UTF-8''" + quote(path.name))
            self.assertIn("sandbox", response.headers["Content-Security-Policy"])
            self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(client.get(url.replace(self.chat.id, other.id)).status_code, 404)
            self.assertEqual(client.get(url.replace(self.run_id, other_run.id)).status_code, 404)
            self.assertEqual(client.get(url, headers={"Origin": "https://example.invalid"}).status_code, 403)
            with repo._transaction() as conn:
                conn.execute("UPDATE artifacts SET content=?", (b"corrupted",))
            self.assertEqual(client.get(url).status_code, 409)
            repo.delete_conversation(self.chat.id)
            self.assertEqual(client.get(url).status_code, 404)
            self.assertEqual(repo._connection.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0], 0)
