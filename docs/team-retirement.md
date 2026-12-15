# Legacy Team retirement

This runbook applies to the discontinued Team executor. Native collaboration, ordinary task
lists, project history and inbox data have independent lifecycles.

## 1. Stop admission

Use the history-only release first. Stop all Web, CLI and worker processes before maintenance.
An interrupted write has an unknown outcome. Never replay a tool or start a native execution
based on an old approval.

## 2. Preserve and verify

Keep a private directory outside the checkout, accessible only to the operator and system.
Treat it as sensitive source and conversation data. Record the application revision and
configuration separately. Keep the history-only release available for offline inspection.

* Inventory the active database, project-local predecessor and per-workspace native stores.
  Use SQLite's online backup API for each database, including those with a WAL. Open an
  independent copy and require `PRAGMA integrity_check` to return `ok` and
  `PRAGMA foreign_key_check` to return no rows. Compare SHA-256 digests.
* Save each repository's refs and detached object IDs from candidate, worktree and integration
  records. Import all reachable objects into separate bare repositories with archive refs.
  Run `git fsck --full`, check out each nonempty candidate and trial in a fresh directory and
  compare the integration tree with the recorded base.
* Copy patches, frozen and retained trees, including ignored and untracked files. Reject
  unexpected junctions. Verify every relative path and digest. A copied `.git` pointer may
  still name the original repository. Recover files into a fresh checkout without that pointer.
  Preserve orphaned trees even when the original repository is unavailable.
* Keep a local manifest of database paths, hashes, refs, worktree registration and file
  inventory. Never publish the manifest or backup. Never merge an integration branch implicitly.

To roll back, stop writers and preserve the newer state separately. Restore the matching
snapshot into a fresh data directory with no stale WAL or SHM files. Select that directory
with the matching history-only application. Verify integrity and references before directing
traffic to the restored instance. A rollback to an older snapshot excludes subsequent writes.

## 3. Seal the v9 state

With the history-only build installed and all writers stopped, run
`python codeagent/web/retire_teams.py DATABASE NEW_BACKUP --offline`. Choose a new file
in the protected backup directory. The command holds a write reservation, verifies a
consistent snapshot, and commits only after integrity and foreign key checks. Inspect
the backup before retrying any failed operation. Never overwrite it.

The migration refuses outstanding runs and overlapping shared, native or inbox lists.
It closes manual and managed runs as cancelled, releases active leases, and marks unfinished
attempts with unknown results. It preserves orphaned leases as evidence. Original task
owners, dependencies, versions and plan receipts stay in history. Private lists become
read-only and startup assigns fresh lists. No approval is transferred to another executor.

## 4. Remove runtime dependencies

The Web host, CLI, mobile bridge, scheduler and tool factory no longer instantiate the
legacy executor. The browser no longer polls its routes. Old Team endpoints and explicit
`useTeam: true` requests return HTTP 410. Existing messages and ordinary run history
stay in the application. Inspect detailed member, integration and observer records on
an isolated copy with the history-only build. Never connect that build to the upgraded store.

Use the offline migration below for an existing v9 store before starting the new runtime.
Native execution, ordinary Plan Mode, shared task dependencies and model timeouts remain supported.

## 5. Upgrade from v9 to v10

Stop all writers, complete the backup and sealing steps, and rehearse on a copy.
Run `python codeagent/web/retire_teams.py DATABASE NEW_SEALED_BACKUP --offline --finalize`
with a second, unused backup path. This operation removes the 21 executor tables, their
indexes and triggers, the cross-feature `database_changes` journal and its observation
triggers. Keep both backups private. The journal may contain copies of ordinary messages.

The upgrade rejects unexpected dependencies and checks foreign keys and SQLite integrity.
It compares all surviving user table rows inside the transaction. Check that
`PRAGMA user_version` returns 10. With sufficient space and the application still stopped,
`VACUUM` can reclaim unused pages. Run integrity and foreign key checks again.
Open twice. The first start creates fresh task lists for detached conversations. No Team
tables or observers should return. The new application refuses unconverted Team databases,
including automatic imports of project-local copies. Inspect those stores separately.
Never use this tool on a native collaboration database.

Remove only registered, dedicated clean worktrees whose entire content and Git objects
have been verified. Inspect ignored files as well as status. Use `git worktree remove`
without force. Keep dirty, locked, shared or unclassified trees, unpublished branches,
snapshot refs and patch files. Restore a removed clean tree with `git worktree add --detach`
using its original path and commit from the private manifest.
