# Interrupted Migrations, Recovery & Resource Tuning

This guide explains how `git2lore migrate --resume` works, when an interrupted migration can resume safely versus when a failed initialization requires starting fresh, which automated tests verify each path, and how to tune resource usage for large repositories.

## How `--resume` works

To continue an interrupted migration, rerun `migrate` with the exact same selection options plus `--resume --lore <lore-cli>`:

```text
git2lore migrate --source <git-repo> --tip <tip> --output <existing-dir> --resume --lore <lore-cli> [same flags...]
```

When `--resume` runs, `git2lore`:

1. Acquires an OS-released process lock (`.git2lore.lock`) inside `<output>` so two migration processes cannot mutate the same destination concurrently.
2. Checks that the requested selection, exclusion records, remote URL (if used), and `--archive-excluded` setting match `plan.json` exactly.
3. Copies any existing `lore/` store into a temporary directory and independently verifies already-persisted revisions, branch tips, paths, bytes, modes, and metadata through the standalone Lore CLI before appending anything.
4. Preserves the Lore revision IDs of every already-checkpointed revision and appends only the remaining revisions, branches, or remote pushes.
5. Writes `mapping.json` only after the full migration succeeds. Re-running `--resume` on an already completed output is idempotent and leaves the destination unchanged.

## When `--resume` succeeds vs. when to start fresh

| Interruption state | Behavior | Action required |
| --- | --- | --- |
| **Before Lore initialization** (`plan.json` exists; `lore/` is missing or empty) | Initializes a fresh Lore store and completes the migration. | Rerun `migrate` with the same options plus `--resume --lore <lore-cli>`. |
| **After Lore initialization** (one or more revisions flushed, before alias creation, or between remote branch pushes) | Verifies the persisted prefix, preserves existing Lore revision IDs, skips already-landed remote branches, and appends the remaining work. | Rerun `migrate` with the same options plus `--resume --lore <lore-cli>`. |
| **Failed initialization or damaged `.lore/` store** (for example, an abrupt OS kill mid-`repository_create` before Lore finishes writing its anchor branch, a non-empty `lore/` directory lacking a `.lore/` store, or a truncated/corrupt internal file such as a 0-byte `level.pending` marker) | Refuses cleanly with exit code `1` and an actionable error without modifying files inside `.lore/`. | Do **not** edit files inside `.lore/` manually. Keep the directory for diagnosis and **start a fresh migration with a new `--output` directory**. |
| **Changed plan or divergent store** (different `--tip`, branches, exclusion sets, `--archive-excluded`, unexpected branch, or out-of-band modification) | Refuses cleanly without mutating the destination directory. | Rerun with the original options, or start a fresh migration with a new `--output` directory. |

## Verified recovery test coverage

The automated suite directly tests pre-initialization, post-initialization, damaged-store, locking, and remote recovery scenarios:

- **Post-initialization recovery:**
  - `tests/test_migration.py`: `test_resumes_abruptly_stopped_write_and_retains_checkpointed_revision` (stops after flushing revision 1, verifies mismatched `--tip` is refused, resumes keeping the exact persisted Lore revision ID, verifies, then confirms a second `--resume` is idempotent) and `test_resumes_and_verifies_file_directory_replacements` (stops after flush 4 across file/directory replacements, resumes, and independently verifies).
  - `tests/test_audit_adversarial.py`: `test_resume_succeeds_before_lore_dir_and_before_alias_creation` (covers resuming both before `lore/` creation and after all commits flushed before alias branch creation).
  - `tests/test_remote.py`: `test_interrupted_remote_push_and_local_write_resume_cleanly` (stops after pushing `main` and after first local flush, resumes cleanly, verifies from a fresh clone, and confirms idempotency) and `test_expired_jwt_and_oidc_store_and_fault_proxy_restart_recovery`.
- **Pre-initialization, failed initialization & guardrails:**
  - `tests/test_migration.py`: `test_resumes_after_interruption_before_lore_initialization`, `test_rejects_unexpected_branch_on_resume`, `test_resume_refuses_a_changed_set_of_excluded_tags`, `test_resume_does_not_follow_a_link_into_the_git_source`, `test_linked_worktree_root_ref_change_fails_verify_and_resume`, and `test_fresh_migration_refuses_lore_directory_created_during_setup`.
  - `tests/test_audit_adversarial.py`: `test_resume_fails_cleanly_when_nonempty_lore_dir_lacks_store` and `test_verify_and_resume_reject_symlink_inside_lore_store`.
  - `tests/test_reliability.py`: `test_recover_wraps_unopenable_lore_store_in_actionable_error`, `test_short_level_pending_fails_cleanly_without_mutating_store`, and `test_abrupt_kill_leaves_no_short_level_pending_and_resumes` (handles both clean resume and mid-`repository_create` safe refusal when `anchor branch is missing`).
  - `tests/test_recovery.py`: `test_excludes_another_process_then_releases` (verifies cross-process `.git2lore.lock` exclusion and release).

## Resource use & performance tuning

- **Large-file streaming:** Payloads larger than 8 MiB are streamed through temporary files and Lore's file-backed upload.
- **Deduplication & batching:** During migration, repeated Git blob IDs reuse the stored Lore address, `revision_tree_add` calls are batched per directory depth, and small non-LFS blobs (up to 8 MiB each, 16 MiB per batch) are prefetched via `git cat-file --batch`.
- **Verification batching:** `verify` batches uncached Git blob reads and hashes the batch in chunks. For offline histories of 8 or more commits, it reuses an isolated ephemeral `lore service` session on a private temporary socket (falling back cleanly to per-command execution if startup fails, and always stopping the service on exit).
- **Temporary disk space:** Reserve temporary disk space for a copy of the Lore store (or a fresh clone for `--remote-url`), the largest materialized snapshot, and one blob batch.
- **Command timeouts:** Git and Lore CLI calls time out after 60 seconds by default. Pass `--command-timeout <seconds>` to raise the limit for a large repository or slow storage. A timed-out run retains partial output for diagnosis or `--resume`.
- **Progress output:** Pass `--progress` to emit throttled stage updates to `stderr` while keeping `stdout` pure JSON (automatic on interactive TTYs), or `--quiet` to suppress them.
