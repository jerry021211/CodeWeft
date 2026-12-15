"""Offline upgrades must preserve ordinary task state and reject ambiguous ownership."""

import sqlite3
import tempfile
import unittest
from pathlib import Path

from codeagent.web.retire_teams import migrate, seal
from codeagent.web.storage import SQLiteRepository, StorageConflictError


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
            run = repo.create_run(self.chat, status='completed')
            repo.create_team_run(conversation_id=self.chat, root_run_id=run.id,
                                 task_list_id=self.list_id, base_commit='a' * 40)

    def test_seal_is_repeatable_and_preserves_private_history(self):
        migrate(self.path, self.backup, seal)
        migrate(self.path, self.path.with_suffix('.second'), seal)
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
        with SQLiteRepository(self.path) as repo:
            self.assertIsNone(repo.get_task_list(self.list_id).archived_at)
