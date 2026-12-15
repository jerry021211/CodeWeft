"""Offline maintenance for the history-only v9 database. Run only with writers stopped."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import re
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


LEGACY_TABLES = frozenset("""
    team_runs team_plan_revisions team_agents agent_sessions agent_session_checkpoints
    task_attempts resource_leases team_messages team_message_consumptions team_commands
    team_base_confirmations worktree_bindings tool_executions attempt_plans candidates
    validation_runs manual_integration_checks team_integrations team_attempt_contracts
    team_contract_approvals team_coordination_issues database_changes
""".split())


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def retained_rows(db):
    """Fingerprint all surviving rows, including local extensions, inside the transaction."""
    import hashlib

    result = {}
    for name in sorted(tables(db) - LEGACY_TABLES):
        if name.startswith("sqlite_"):
            continue
        digest = hashlib.sha256()
        for row in db.execute(f"SELECT * FROM {quote(name)} ORDER BY rowid"):
            digest.update(repr(tuple(row)).encode("utf-8"))
            digest.update(b"\n")
        result[name] = digest.digest()
    return result


def finalize(db):
    """Remove only sealed legacy data. Abort on any unexpected reference or row change."""
    if 'retired' not in {r[1] for r in db.execute("PRAGMA table_info(task_lists)")}:
        raise ValueError("Seal before finalizing")
    if db.execute("""
        SELECT 1 FROM team_runs t LEFT JOIN task_lists l ON t.task_list_id=l.id
        WHERE t.state NOT IN ('completed','cancelled','failed','closed_with_unmerged_candidates')
           OR l.retired IS NOT 1 OR l.archived_at IS NULL
           OR EXISTS (SELECT 1 FROM conversations c WHERE c.active_task_list_id=l.id)
    """).fetchone() or db.execute("SELECT 1 FROM resource_leases WHERE state='active'").fetchone():
        raise ValueError("Seal before finalizing")
    if db.execute("SELECT 1 FROM planning_sessions WHERE target='team'").fetchone():
        raise ValueError("Seal old plans before finalizing")

    if db.execute("SELECT 1 FROM runs WHERE status IN ('running','queued')").fetchone():
        raise ValueError("Active run after sealing")
    if db.execute("SELECT 1 FROM task_attempts WHERE write_enabled!=0 AND state NOT IN "
                  "('succeeded','failed','cancelled','orphaned')").fetchone():
        raise ValueError("Unsealed attempts")
    before = retained_rows(db)
    pending = LEGACY_TABLES & tables(db)
    refs = {name: {row[2] for row in db.execute(f"PRAGMA foreign_key_list({quote(name)})")}
            for name in tables(db)}
    if any(refs[name] & pending for name in tables(db) - pending):
        raise ValueError("Retained table references legacy data")

    triggers = db.execute("SELECT name,tbl_name,sql FROM sqlite_master WHERE type='trigger'").fetchall()
    for name, table, sql in triggers:
        if name in {f"observe_{table}_{action}" for action in ('insert', 'update', 'delete')}:
            if "insert into database_changes" in sql.lower():
                db.execute(f"DROP TRIGGER {quote(name)}")
                continue
        if table not in pending and any(re.search(rf"\b{entry}\b", sql, re.I) for entry in pending):
            raise ValueError("Unexpected trigger dependency")
    for (sql,) in db.execute("SELECT sql FROM sqlite_master WHERE type='view'"):
        if any(re.search(rf"\b{entry}\b", sql, re.I) for entry in pending):
            raise ValueError("Unexpected view dependency")

    while pending:
        children = pending - set().union(*(refs[name] - {name} for name in pending))
        if not children:
            raise ValueError("Circular legacy references")
        for name in sorted(children):
            db.execute(f"DROP TABLE {quote(name)}")
        pending -= children
    if tables(db) & LEGACY_TABLES or retained_rows(db) != before:
        raise ValueError("Unexpected migration result")
    db.execute("PRAGMA user_version=10")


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
    parser.add_argument('--finalize', action='store_true',
                        help='Remove the sealed Team schema and observer journal, upgrading to v10')
    args = parser.parse_args()
    migrate(args.database, args.backup, finalize if args.finalize else seal)
