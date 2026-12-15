"""Offline upgrades must preserve ordinary task state and reject ambiguous ownership."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from codeagent.web.retire_teams import LEGACY_TABLES, finalize, migrate, seal
from codeagent.web.storage import SQLiteRepository, StorageConflictError, StorageError


class RetirementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'state.db'
        self.backup = self.path.with_name('backup.db')
        with SQLiteRepository(self.path) as repo:
            chat = repo.create_conversation(workspace=temp.name)
            self.chat = chat.id
            self.list_id = chat.active_task_list_id
            self.task = repo.create_task(self.list_id, subject='Preserve', description='Original').task
            repo.create_run(self.chat, status='completed')
            db = repo._connection
            db.executescript("""
                CREATE TABLE team_runs(id TEXT PRIMARY KEY, conversation_id, task_list_id, state,
                                       integration_mode, updated_at);
                CREATE TABLE tool_executions(status, finished_at);
                CREATE TABLE worktree_bindings(write_enabled);
                CREATE TABLE resource_leases(state, released_at);
                CREATE TABLE task_attempts(state, result_unknown, write_enabled, updated_at);
                CREATE TABLE agent_sessions(state, current_attempt_id, updated_at);
                CREATE TABLE database_changes(entry);
                CREATE TRIGGER observe_tasks_insert AFTER INSERT ON tasks
                    BEGIN INSERT INTO database_changes VALUES (NEW.id); END;
                CREATE TABLE extra_state(id TEXT PRIMARY KEY);
                INSERT INTO extra_state VALUES ('keep');
                PRAGMA user_version=9;
            """)
            db.execute("INSERT INTO team_runs VALUES ('legacy',?,?,'running','manual',NULL)",
                       (self.chat, self.list_id))

    def test_seal_is_repeatable_and_preserves_private_history(self):
        migrate(self.path, self.backup, seal)
        migrate(self.path, self.path.with_suffix('.second'), seal)
        migrate(self.path, self.path.with_suffix('.sealed'), finalize)
        with SQLiteRepository(self.path) as repo:
            chat = repo.get_conversation(self.chat)
            self.assertNotEqual(chat.active_task_list_id, self.list_id)
            self.assertEqual(repo.get_task_resource(self.list_id, self.task.id).task, self.task)
            with self.assertRaises(StorageConflictError):
                repo.update_task_list(self.list_id, archived=False)
            with self.assertRaises(StorageConflictError):
                repo.update_task(self.list_id, self.task.id, changes={'subject': 'Changed'})
        with sqlite3.connect(self.backup) as original:
            self.assertEqual(original.execute("SELECT active_task_list_id FROM conversations").fetchone(),
                             (self.list_id,))
        original.close()

    def test_conflict_rolls_back_and_backup_is_never_overwritten(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE task_lists SET scope='workspace_shared'")
        db.close()
        with self.assertRaisesRegex(ValueError, 'shared'):
            migrate(self.path, self.backup, seal)
        with self.assertRaises(FileExistsError):
            migrate(self.path, self.backup, seal)
        with sqlite3.connect(self.path) as db:
            self.assertIsNone(db.execute("SELECT archived_at FROM task_lists").fetchone()[0])
        db.close()

    def test_offline_only_and_no_observer_reinstall_on_restart(self):
        with self.assertRaisesRegex(StorageError, 'Legacy Team'):
            SQLiteRepository(self.path)
        with self.assertRaisesRegex(ValueError, 'Seal'):
            migrate(self.path, self.backup, finalize)
        migrate(self.path, self.path.with_suffix('.before'), seal)
        migrate(self.path, self.path.with_suffix('.sealed'), finalize)
        for _ in range(2):
            with SQLiteRepository(self.path) as repo:
                db = repo._connection
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 10)
                names = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
                self.assertFalse(names & LEGACY_TABLES)
                self.assertNotIn("observe_tasks_insert", names)
                self.assertIn("native_recovery_run_delete", names)
                self.assertEqual(db.execute("SELECT id FROM extra_state").fetchone()[0], 'keep')
                chat = repo.create_conversation(workspace='.')
                task = repo.create_task(chat.active_task_list_id, subject="Test", description="New").task
                repo.update_task(chat.active_task_list_id, task.id, changes={"subject": "Changed"})
                self.assertTrue(repo.delete_conversation(chat.id))
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    def test_retained_reference_prevents_drop(self):
        migrate(self.path, self.backup, seal)
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE external_ref(team_id REFERENCES team_runs(id) ON DELETE CASCADE)")
            db.execute("INSERT INTO external_ref VALUES ('legacy')")
        db.close()
        with self.assertRaisesRegex(ValueError, "Retained"):
            migrate(self.path, self.path.with_suffix('.sealed'), finalize)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM team_runs").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM external_ref").fetchone()[0], 1)
        db.close()

    def test_legacy_plan_is_detached_without_consuming_single_approval(self):
        with sqlite3.connect(self.path) as db:
            db.execute("""INSERT INTO planning_revisions
                (id,conversation_id,revision,status,title,markdown,payload_json,content_hash,
                 run_id,created_at,updated_at)
                VALUES ('p',?,1,'approved','plan','source','{"target":"team"}','hash','r','t','t')""",
                       (self.chat,))
            db.execute("INSERT INTO planning_sessions VALUES (?,'planning','team','p')", (self.chat,))
        db.close()
        migrate(self.path, self.backup, seal)
        migrate(self.path, self.path.with_suffix('.sealed'), finalize)
        with SQLiteRepository(self.path) as repo:
            plan = repo.get_planning_revision('p')
            self.assertEqual(plan['status'], 'withdrawn')
            self.assertTrue(plan['read_only'])
            self.assertIsNone(repo.planning_state(self.chat)['active_plan_id'])
            self.assertEqual(repo.pending_plan_launches(), [])
            repo.set_planning_mode(self.chat, 'planning')
            single = repo.save_planning_revision(self.chat, run_id='r', title='Single',
                                                  markdown='ordinary', submit=True)
            repo.decide_planning_revision(single['id'], single['content_hash'], 'approve')
            self.assertEqual([p['id'] for p in repo.pending_plan_launches()], [single['id']])

    def test_unrecognized_observer_dependency_rolls_back_ddl(self):
        migrate(self.path, self.backup, seal)
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TRIGGER custom_history AFTER UPDATE ON tasks
                          BEGIN INSERT INTO database_changes VALUES (NEW.id); END""")
        db.close()
        with self.assertRaisesRegex(ValueError, "trigger dependency"):
            migrate(self.path, self.path.with_suffix('.sealed'), finalize)
        with sqlite3.connect(self.path) as db:
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master")}
            self.assertTrue({'observe_tasks_insert', 'database_changes', 'team_runs'} <= names)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
        db.close()

    def test_row_fingerprints_compare_values_across_readers(self):
        from codeagent.web.retire_teams import retained_rows
        with sqlite3.connect(self.path) as db:
            original = retained_rows(db)
            db.row_factory = sqlite3.Row
            self.assertEqual(retained_rows(db), original)
            db.execute("UPDATE tasks SET subject='Different'")
            self.assertNotEqual(retained_rows(db), original)
        db.close()
