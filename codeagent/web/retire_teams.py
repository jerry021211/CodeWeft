"""Offline maintenance for the history-only v9 database. Run only with writers stopped."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3


def verify(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("SQLite integrity check failed")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Broken foreign key")


def tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def seal(db):
    """Detach private lists, keeping tasks, dependencies, ownership and version history."""
    now = datetime.now(timezone.utc).isoformat()
    if db.execute("SELECT 1 FROM runs WHERE status IN ('queued','running','cancelling',"
                  "'waiting_approval','waiting_user','waiting_input')").fetchone():
        raise ValueError("Resolve outstanding runs before maintenance")
    if db.execute("SELECT 1 FROM tool_executions WHERE finished_at IS NULL "
                  "AND status IN ('started','running','pending')").fetchone():
        raise ValueError("Unresolved tool execution")
    if db.execute("""
        SELECT 1 FROM team_runs t JOIN task_lists l ON l.id=t.task_list_id
        WHERE l.scope!='conversation_private' OR l.origin_conversation_id IS NOT t.conversation_id
           OR EXISTS (SELECT 1 FROM conversations c WHERE c.active_task_list_id=l.id
                      AND c.id!=t.conversation_id)
           OR EXISTS (SELECT 1 FROM agent_executions a WHERE a.task_list_id=l.id)
    """).fetchone():
        raise ValueError("Review shared or native lists separately")
    if 'inbox_accounts' in tables(db) and db.execute("""
        SELECT 1 FROM inbox_accounts i JOIN team_runs t ON i.task_list_id=t.task_list_id
    """).fetchone():
        raise ValueError("Review inbox task references separately")

    if 'retired' not in {r[1] for r in db.execute("PRAGMA table_info(task_lists)")}:
        db.execute("ALTER TABLE task_lists ADD COLUMN retired INTEGER NOT NULL DEFAULT 0")
    db.execute("UPDATE task_lists SET archived_at=COALESCE(archived_at,?), retired=1 "
               "WHERE id IN (SELECT task_list_id FROM team_runs) AND retired=0", (now,))
    db.execute("UPDATE conversations SET active_task_list_id=NULL WHERE active_task_list_id "
               "IN (SELECT task_list_id FROM team_runs)")
    legacy_ids = [r[0] for r in db.execute("""
        SELECT id FROM planning_revisions
        WHERE team_run_id IS NOT NULL OR json_extract(payload_json,'$.target')='team'
           OR json_extract(payload_json,'$.existing_team_id') IS NOT NULL
           OR json_type(payload_json,'$.team_input') IS NOT NULL
           OR id IN (SELECT active_plan_id FROM planning_sessions WHERE target='team')
    """)]
    db.executemany("""
        UPDATE planning_revisions SET read_only=1,
            status=CASE WHEN status IN ('draft','submitted','approved','starting','blocked')
                        THEN 'withdrawn' ELSE status END
        WHERE id=?
    """, [(key,) for key in legacy_ids])
    reset = "UPDATE planning_sessions SET mode='off',target='single',active_plan_id=NULL WHERE "
    db.executemany(reset + "active_plan_id=?", [(key,) for key in legacy_ids])
    db.execute(reset + "target='team'")
    db.execute("UPDATE resource_leases SET state='released',released_at=? WHERE state='active'", (now,))
    db.execute("UPDATE worktree_bindings SET write_enabled=0 WHERE write_enabled!=0")
    db.execute("UPDATE task_attempts SET state='orphaned',result_unknown=1,write_enabled=0,"
               "updated_at=? WHERE state NOT IN ('succeeded','failed','cancelled','orphaned')", (now,))
    db.execute("UPDATE agent_sessions SET state='shutdown',current_attempt_id=NULL,updated_at=? "
               "WHERE state NOT IN ('shutdown','failed','lost')", (now,))
    for mode in ('manual', 'managed'):
        db.execute("UPDATE team_runs SET state='cancelled',updated_at=? WHERE integration_mode=? "
                   "AND state NOT IN ('completed','failed','cancelled','closed_with_unmerged_candidates')",
                   (now, mode))
    if db.execute("SELECT 1 FROM team_runs WHERE integration_mode NOT IN ('manual','managed')").fetchone():
        raise ValueError("Unknown integration mode")


def migrate(path, backup, operation):
    """Hold a reserved lock across the consistent snapshot and the entire migration."""
    path = Path(path).resolve(strict=True)
    backup = Path(backup).resolve()
    with closing(sqlite3.connect(path, timeout=0)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] != 9 or 'team_runs' not in tables(db):
                raise ValueError("Expected a history-only v9 database")
            backup.touch(exist_ok=False)
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as source:
                with closing(sqlite3.connect(backup)) as snapshot:
                    source.backup(snapshot)
            with closing(sqlite3.connect(backup.as_uri() + '?mode=ro', uri=True)) as check:
                verify(check)
            operation(db)
            verify(db)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('backup', type=Path)
    parser.add_argument('--offline', action='store_true', required=True,
                        help='Confirm that all application processes and workers have stopped')
    args = parser.parse_args()
    migrate(args.database, args.backup, seal)
