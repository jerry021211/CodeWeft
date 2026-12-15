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
