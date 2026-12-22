# git2lore study guide

Use this guide to explain, debug and maintain the implemented components. Exercises use disposable fixtures. [Phase 0 setup and commands](experiments/phase0/README.md)

## Reference roadmap

Use Git internals and the Phase 0 limits during preflight. Bring in the Lore model, SDK, migration and metadata when connecting preflight to the writer. Cover standalone verification and negative tests alongside the readback component. The roadmap can also be followed in order for a deeper review.

| Module | What to learn | Source and practical work |
| --- | --- | --- |
| **1. How Git works internally** | Worktree, index, content-addressed object database, commits, parent links, trees, blobs, references, branches and `HEAD`. Explain why historical reads can use committed objects directly. | Trace `create_git_fixture`, `commit_ids` and `read_snapshot`. Follow `HEAD` to a commit and tree, then compare the blob IDs for a stable file and an edited file across history. [Git fixture](experiments/phase0/git_fixture.py) |
| **2. Lore architecture and its revision model** | Offline repository and instance, disk-backed content store, revision tree, branch tip, revision numbers and hashes. Trace the relationship between stored bytes, content addresses and tree nodes. | Draw the reference chain for a Lore file, then inspect a fixture branch and revision with the CLI. [Experiment guide](experiments/phase0/README.md) · [Lore writer](git2lore/lore_writer.py) |
| **3. Lore SDK and native API** | Python package version versus native library build, typed arguments and events, handle lifetimes and the relationship between the Python API and the released C API. | Trace `require_sdk_version`, `one_event`, `open_store`, `load_tree` and `store_blob`. Run the one-file smoke test and identify where each handle closes. [Lore writer](git2lore/lore_writer.py) · [Smoke test](experiments/phase0/smoke.py) |
| **4. The Phase 0 migration algorithm** | Enumerate the three commits from oldest to newest, read committed snapshots and metadata, diff consecutive path/byte maps, apply deletes, adds and edits on one open Lore tree, and commit each result. Track the Git-to-Lore mapping and source fingerprint. | Predict the operations for revisions 2 and 3. Run the migration and inspect `mapping.json`. [Migration entry point](experiments/phase0/migrate_fixture.py) · [Tree updates](git2lore/lore_writer.py) |
| **5. Metadata preservation** | Git authors versus committers, raw identity headers, epoch seconds versus milliseconds, UTC offsets, complete messages and the original Git object ID. Explain the native timestamp and the custom metadata fields. | Compare one raw Git commit with Lore `revision info`. Account for both dates and offsets. [Git metadata parser](experiments/phase0/git_fixture.py) |
| **6. Independent verification** | Discover history from the standalone Lore CLI, check parents and typed metadata, sync snapshots in a temporary copy, compare paths, raw bytes and regular-file modes, and cross-check the mapping and fingerprints. Identify the shared Git snapshot reader and the separate metadata extraction path. | Run the verifier and trace one result from the JSON report back to the Git and Lore reads. [Verifier](experiments/phase0/verify_fixture.py) · [CLI adapter](experiments/phase0/lore_cli.py) |
| **7. Positive and negative tests** | What the one-file smoke test proves, which behaviors the full positive test exercises, and how the negative test ensures misleading data fails verification. | Run both integration tests. Trace how the negative case changes persisted bytes and a message and supplies a wrong mapping entry. Diagnose one mismatch using the error text and verifier code. [Smoke test](experiments/phase0/smoke.py) · [Integration tests](experiments/phase0/test_phase0.py) |
| **8. Architectural limits and MVP concepts** | Distinguish the three-commit Windows x64 fixture from general migration. Study linear-history selection, supported-input checks, unsupported Git modes and features, byte and path safety, isolated output, partial failures, resource limits and diagnostics. | Classify sample inputs as inside the evidence, unsupported by the probe, or still untested. Explain the scope and failure behavior of each MVP component. [Fixture limits](experiments/phase0/README.md#independent-verification) |

## Module 1 lab

Run from the git2lore checkout in PowerShell. The fixture setup needs Git and Python 3.12. It calls the same `create_git_fixture` function used by the migration, and creates its own repository under the temporary directory.

```powershell
$lessonRepo = Join-Path ([IO.Path]::GetTempPath()) ('git2lore-lesson-' + [guid]::NewGuid().ToString('N'))
Push-Location experiments/phase0
try {
    py -3.12 -B -c 'from pathlib import Path; import sys; from git_fixture import create_git_fixture; create_git_fixture(Path(sys.argv[1]))' $lessonRepo
} finally {
    Pop-Location
}

git -C $lessonRepo symbolic-ref HEAD
git -C $lessonRepo rev-parse HEAD
git -C $lessonRepo cat-file -p HEAD
git -C $lessonRepo ls-tree -r -t HEAD
git -C $lessonRepo cat-file -t HEAD:stable.txt
```

Compare the blob IDs for `stable.txt` and `assets/data.bin` across the three commits.

```powershell
$commits = @(git -C $lessonRepo rev-list --reverse HEAD)
foreach ($commit in $commits) {
    $stable = git -C $lessonRepo rev-parse "${commit}:stable.txt"
    $binary = git -C $lessonRepo rev-parse "${commit}:assets/data.bin"
    "$($commit.Substring(0, 7))  stable=$stable  binary=$binary"
}
```

1. What does `HEAD` point to in this fixture, and which object does the branch reference identify?
2. Which blob IDs changed? What does that tell you about the file bytes and how Git stores snapshots?
3. `remove.txt` is absent from the current checkout. How could `read_snapshot` still read its bytes from the first commit? Which kind of object stores the filename?

## Preflight walkthrough

Preflight checks the graph and tree entries for one explicitly selected Git tip. The CLI resolves the ref once and passes the pinned commit ID to the graph reader. A root has no parent, a linear commit has one, and a merge has multiple parents. The graph reader walks newest first so it can report the merge before encountering its divergent ancestors. The successful plan lists commits oldest first for the writer. [CLI entry point](git2lore/__main__.py) · [Preflight implementation](git2lore/preflight.py)

Run these commands from the project checkout after creating `$lessonRepo` in the lab.

```powershell
py -3.12 -B -m git2lore preflight --source $lessonRepo --tip refs/heads/main
py -3.12 -B -m git2lore preflight --source $lessonRepo --tip 'HEAD~1'
```

The first command prints a JSON plan with three commit IDs and the second prints two. `tree_entries()` reads each commit's NUL-delimited tree listing from `git ls-tree -r -t -z`. It accepts `040000` trees and `100644` and `100755` blobs with UTF-8 paths, and yields each file as a `GitBlob(oid, mode)`. A rejection exits with status 1 and a diagnostic on stderr. [Tree checks](git2lore/preflight.py) · [Phase 0 fixture reader](experiments/phase0/git_fixture.py)

The symlink and submodule test gives you a focused debugging example.

```powershell
py -3.12 -B -m unittest discover -s tests -v -k test_preflight_rejects_symlinks_and_submodules
```

Each case commits an unsupported entry on top of the fixture. The reported commit and path lead to the failing tree entry. On a repository with a diagnostic like this, use `git -C $lessonRepo ls-tree -r <commit> -- <path>` with the reported source, commit and path to inspect the mode. [Adversarial tests](tests/test_audit_adversarial.py)

1. Why can preflight reject a history even when the tip contains only supported entries?
2. What does a successful plan establish about the Git history? What would independent verification still need to establish after a migration?

## Linear migration and independent readback

`inspect_source()` validates every selected snapshot and raw metadata record. `migrate()` reserves a new destination outside the source's worktrees and Git directories, then feeds snapshots and metadata to the Phase 0 writer. The writer compares path maps, retrieves changed blobs by Git object ID, and uses Lore's zero address for empty files. It emits the mapping after all revisions commit. [Source validation](git2lore/git_source.py) · [Migration](git2lore/migrate.py) · [Lore writer](git2lore/lore_writer.py)

`verify()` discovers persisted history via the standalone Lore CLI inside a temporary store copy. It compares the discovered parent chain and mapping, Git pretty-printed metadata, file digests, modes and path sets. Use the report to locate a failing revision and path. The negative production test supplies a same-length Git history with a different final message and file. [Verifier](git2lore/verify.py) · [Production integration tests](tests/test_migration.py)

After the fixture lab, run from the checkout with the pinned SDK and CLI configured in the [Phase 0 setup](experiments/phase0/README.md#windows-x64-setup).

```powershell
$run = Join-Path ([IO.Path]::GetTempPath()) ('git2lore-mvp-' + [guid]::NewGuid().ToString('N'))
& $probePy -B -m git2lore migrate --source $lessonRepo --tip main --output $run
& $probePy -B -m git2lore verify --source $lessonRepo --tip main --output $run --lore $probeLore
```

## Suggested starting point

Start with the Git object lab and use the historical-mode test to connect object traversal to production preflight.

## Branches and merges

The planner assigns each first-parent line to a Lore branch. A Git branch pointing to an already-assigned commit becomes a ref alias at the same Lore revision. Unnamed side lines retained by a merge get deterministic internal names. The SDK loads the first parent's tree and receives the second parent separately, so the writer recreates Git's committed merge result. Verification finds local branch tips through the CLI and walks both parent edges to recover commit identities from stored metadata. [Graph planner](git2lore/graph.py) · [Lore writer](git2lore/lore_writer.py) · [Verifier](git2lore/verify.py)

Run the `test_preserves_branches_alias_and_both_merge_parents` integration test. Trace the four cases in its fixture: a separate main-line commit, a named side line, a second name at the same tip, and a merged line without a surviving Git branch. [Integration test](tests/test_migration.py)

## File modes

Lore stores a caller-defined 13-bit mode per file node and reads bit 0 as the executable bit. git2lore maps Git `100644` to `0o644` and `100755` to `0o755`. Because the snapshot value carries the mode, a commit that only flips the executable bit still modifies the node. The verifier compares the mode in `lore file info` with Git's. On POSIX it also checks the executable bit of the materialized file, which Windows cannot represent. Run `test_preserves_executable_modes_and_mode_only_changes` and `test_verifier_detects_a_lost_executable_bit`. [Lore v0.16.0 header](https://github.com/EpicGames/lore/blob/v0.16.0/lore-capi/lore.h) · [Writer](git2lore/lore_writer.py) · [Verifier](git2lore/verify.py)

## Tags and notes

Lore `0.16.0` has no tags or notes. `refs.py` lists `refs/tags/` and `refs/notes/` before any output exists and refuses them unless the caller passes `--exclude-tags` or `--exclude-notes`. Excluded refs and their targets go into `plan.json` and `mapping.json`, so resume refuses a changed set and verify detects one. Lightweight tags point at commits, annotated tags at tag objects, and notes refs at notes commits. The record keeps the ref's direct target in each case. The same inventory also refuses replace refs, and refuses remotes, the stash and other non-branch refs unless `--exclude-other-refs` records them. Linear mode refuses a second local branch so that branch cannot be omitted without `--all-branches`. [Ref policy](git2lore/refs.py) · [Tests](tests/test_preflight.py)

`git show-ref --exists` checks the exact root ref before `rev-parse` reads its ID. This keeps a branch such as `refs/heads/ORIG_HEAD` distinct from the root `ORIG_HEAD`. `FETCH_HEAD` and `MERGE_HEAD` can point to several objects, so the planner uses `git rev-parse --git-path` to locate those files and retains every target in file order. Run `test_records_and_checks_secondary_fetch_head_target` to see `verify` and `--resume` reject a change to the second fetched target. [Root-ref reader](git2lore/refs.py) · [Integration test](tests/test_migration.py)

## Commit signatures

A `gpgsig` (or `gpgsig-sha256`) header signs the exact bytes of a Git commit object. Lore revisions are different objects, so a copied signature could never verify. `parse_commit` in `git_source.py` skips a signature header and its space-prefixed continuation lines only when `--exclude-signatures` is given. Any other continuation line, duplicate signature or extra header is still refused. The signed commit IDs are collected in history order into `plan.json` and `mapping.json`. The verifier finds them again by a different route (`git show --format=raw`) and compares the two lists. To follow the header parsing, run `test_refuses_signed_commits_unless_explicitly_excluded`. [Header parser](git2lore/git_source.py) · [Tests](tests/test_preflight.py)

## Git LFS

A Git LFS pointer stores the SHA-256 and size of a payload. `lfs.py` parses canonical pointers, resolves the local content-addressed file and checks the actual bytes. The migration verifies the file again if it reads the payload later. Independent readback compares Lore bytes with the digest and size from the source pointer. Run the LFS integration tests to observe missing, corrupt, extended and valid pointers. [LFS implementation](git2lore/lfs.py) · [Git LFS specification](https://github.com/git-lfs/git-lfs/blob/main/docs/spec.md)

## Recovery and resume

The plan fixes the source commit order, branch selections, Lore build and LFS identities before the first revision. Each Lore commit is flushed. Recovery walks persisted branch tips on a temporary copy, verifies the completed prefix, and opens the real store at the recorded parents for remaining commits. The writer lock belongs to the process and releases on termination. The abrupt-exit integration test stops after a flush and checks that resume retains the first Lore revision ID. [Recovery](git2lore/recovery.py) · [Migration](git2lore/migrate.py) · [Interruption test](tests/test_migration.py)

## Larger snapshots and packaging

Follow `payload_for()` for a blob above 8 MiB. The Git subprocess or LFS copy streams bytes into an isolated temporary file, then the Lore SDK stores that file. The verifier hashes a temporary Git blob file and the materialized Lore file independently. The many-entry fixture also exercises bounded argument groups for `lore file info`. Run `test_streams_large_git_and_lfs_payloads_with_many_paths` and trace the ordinary blob and resolved LFS paths. [Migration](git2lore/migrate.py) · [Native writer](git2lore/lore_writer.py) · [Verifier](git2lore/verify.py) · [Large fixture](tests/test_migration.py)

Install the local wheel in a new environment and run the console command outside the checkout. This checks that production code uses the packaged adapters and avoids relying on the Phase 0 directory on the import path. [Release preparation](RELEASING.md)

## Replacing files and directories

Read update_tree in [lore_writer.py](git2lore/lore_writer.py) and run test_resumes_and_verifies_file_directory_replacements. The writer identifies shared paths whose node type changed and sends the deletion before the replacement. Lore readback checks the directory and its nested file at the interrupted revision, then checks the executable that replaces it. The same tests explain why editing an existing file and replacing an entire node use different SDK calls.

A detached checkout points straight to an object ID. It can hold work outside every local branch. Follow record_detached_heads in [refs.py](git2lore/refs.py) and run test_detects_unselected_detached_worktree_history. Compare git for-each-ref refs/heads with git worktree list --porcelain in a disposable fixture. Run test_preserves_criss_cross_merges_and_a_branch_alias to see two lines merge each other's earlier tips and a later merge preserve both results.

The verifier batches new blob IDs with git cat-file --batch and checks every response header, byte count and terminator. It reads ordinary payloads in chunks and extracts the expected size and digest from LFS pointers. Run test_batches_and_streams_git_objects_and_interprets_lfs_pointers. Then run test_resumes_after_interruption_before_lore_initialization to see the distinction between an empty planned directory and a damaged nonempty store.

Run test_preserves_case_only_renames_with_nested_edits. Follow apply_case_renames in [lore_writer.py](git2lore/lore_writer.py). It moves directories first, then resolves children under the new spelling. Compare a move plus mode/content update with the file/directory replacement case, which uses deletion and addition.

## Remote migration and write batching

Read [remote.py](git2lore/remote.py) alongside `write_graph()` in [lore_writer.py](git2lore/lore_writer.py) and `verify_remote()` in [verify.py](git2lore/verify.py). Follow the order: URL validation (`lore`, `lores`, `grpc`, `grpcs`), TLS/auth resolution (tokens read from files or environment variables only, never argv, never written to JSON records, and refused over non-loopback plaintext), fresh remote check, local offline writes with OID caching, batched `storage_put`, and depth-batched `revision_tree_add`, independent pre-push verification on a disposable copy, remote branch validation (`force=False`), owning branches before aliases, bounded visibility confirmation (`wait_for_remote_branches()`), and independent cached clone readback.

For TLS and authentication testing, `RemoteTlsAndAuthLoopbackTest` in [test_remote.py](tests/test_remote.py) generates a disposable CA, server leaf certificate, and RSA JWT signing keypair using `openssl`, serves synthetic OIDC discovery and JWKS endpoints on `127.0.0.1`, and proves that missing CAs, missing tokens, and wrong-audience tokens all fail before creating output while valid tokens migrate and verify end-to-end without leaking secrets.

## Batched Git and Lore pipelines and linked-worktree refs

- **Preflight & metadata batching:** `read_commits_batch()` in [git_source.py](git2lore/git_source.py) parses commits via `git cat-file --batch` (256 per call) and caches the validated metadata so `migrate` does not re-read every commit. Blob validation also batches unique OIDs across commits (256 per call).
- **Independent verifier batching:** `batch_git_details()` in [verify.py](git2lore/verify.py) reads Git's pretty-printed metadata (`git show -z`, 128 per call) as a separate path from the writer's object parser. Large snapshots (>32 files) use `lore file info --targets <tempfile>` outside the repository. Disposable local store copies in `verify` and `recover` pass `--no-gc --no-background-flush --fast-flush` (never used on real output stores or online remote commands).
- **Sibling worktree root refs:** `_read_sibling_worktree_root_refs()` in [refs.py](git2lore/refs.py) inspects per-worktree root refs (`ORIG_HEAD`, `MERGE_HEAD`, `FETCH_HEAD`, etc.) across the main worktree and every linked worktree under `git-common-dir`, recording them as `worktree/<label>/<name>` without exposing local filesystem paths.
- **Progress reporting:** `_ProgressReporter` in [__main__.py](git2lore/__main__.py) writes throttled single-line status updates to `stderr` (`--progress` or interactive TTYs), leaving `stdout` pure JSON for scripting.

## Sidecar archives, retries, fault testing, and ephemeral `lore service`

- **Non-native lossless sidecar (`sidecar.py`):** Lore `0.16.0` cannot natively represent tags, notes, arbitrary root refs, or Git commit signatures. When `--archive-excluded` is passed, `write_excluded_archive()` saves exact raw Git bytes (`objects/<oid>.raw`), a verified bundle of commit-ish `refs/*` (`excluded-refs.bundle`), a disclaimer (`README.txt`), and a SHA-256 `manifest.json` (`native_lore_history: false`) under `<output>/excluded-archive/`. `verify_excluded_archive()` rejects symlinks/junctions, extra files, 1-byte raw or bundle corruption, and deleted manifests. Read [sidecar.py](git2lore/sidecar.py) and [test_sidecar.py](tests/test_sidecar.py).
- **Transient retries and token rotation (`remote.py`):** `retry_remote()` retries transient transport failures with exponential backoff while leaving permanent errors, TLS failures, and destination conflicts untouched. Auth errors (`errorCode` 16/17) retry only when `--access-token-file` or `--identity-token-file` changed on disk; `lore_writer.py` also proactively reloads token files before each branch push and re-checks `remote_publish_plan()` on retry to skip branches that already landed.
- **Fault proxy, OIDC store, server restarts, and mTLS limits:** `_FaultProxy` in [test_remote.py](tests/test_remote.py) is a stdlib TCP proxy that injects initial refusals (`refuse_first_n`) and per-chunk latency (`latency_s`). Live tests showed `loreserver 0.16.0` defaults `flush_delay_seconds = 10` (so hard-stopping before flush drops newly created repo catalog entries), `LORE_AUTH_STORE=fallback` + `LORE_AUTH_PATH` isolates OIDC credentials from OS keyrings (with JWT `root_domains` required by `lore auth login`), and `lore 0.16.0` CLI/SDK binaries contain no client-certificate mTLS options.
- **Ephemeral `lore service` reuse (`lore_cli.py`):** for offline verification and recovery batches of at least 8 commits, `lore_service_session()` runs an isolated `lore service` on a temporary `LORE_SERVICE_SOCKET` (`LORE_USE_SERVICE=1`), falls back to per-command execution if startup fails, and always stops/reaps the process in `finally`. It is never used for online remote calls. Both `read_git()` and `lore_cli.py` pass `stdin=subprocess.DEVNULL` (when `payload is None`) so child processes never deadlock on inherited console stdin handles.

## Onboarding and usability improvements

- **Built-in `fetch-lore` (`git2lore/fetch_lore.py`):** exposes the pinned SHA-256-verified downloader directly as `git2lore fetch-lore --output <path> [--server]` so wheel-only users do not need a source checkout. `scripts/fetch_lore.py` delegates to it for compatibility.
- **Single-pass preflight (`preflight.py`, `refs.py`, `git_source.py`):** `collect_preflight()` collects all ref exclusions, linear-mode branch issues, unexcluded signed commits, detached HEADs, and unsupported tree/header/blob errors before failing once with a numbered summary and `Suggested flags:` line.
- **Read-only `--include-remote` (`graph.py`, `refs.py`):** merges non-symbolic `refs/remotes/<remote>/*` tips into the migration plan without touching the source Git repo, refusing divergent local/remote tips and collisions while still tracking `<remote>/HEAD` and other remotes under `excluded_refs`.
- **Branch-advancement verification messages (`verify.py`):** `discover_revisions()` compares tip hashes against `mapping.json` so native post-migration Lore commits report which branch advanced past its migrated revision rather than only flagging a missing `git-commit` key.

## Upstream Lore `0.16.0` reliability lessons and `Starfield Dodger` demo

- **Why remote migration is marked Experimental (`EpicGames/lore#290`, `EpicGames/lore#289`):** `loreserver 0.16.0` acknowledges pushes before flushing store metadata to disk (`flush_delay_seconds`). Killing the server within that window loses the pushed revision (or the entire repo if `flush_delay_seconds = 0`). `git2lore` mitigates `EpicGames/lore#289` by writing and verifying the full graph locally offline before pushing, and detects lost remote state loudly during `verify --remote-url`, but cannot override server crash durability. Always keep the verified offline output as your durable copy.
- **Why `git2lore` never trusts `lore repository verify` alone (`EpicGames/lore#251`):** a remote thin clone omits older revisions' file bytes, yet `lore --offline repository verify` still exits `0`. `git2lore verify` reads and SHA-256-verifies every historical revision independently—returning structured JSON `status: "fail"` if any historical byte is missing.
- **Handling damaged local stores cleanly (`EpicGames/lore#187`):** Lore `0.16.0` closes the `level.pending` truncation window via temp-file + atomic rename, but pre-existing 0-byte `level.pending` files still block opening. `recovery.py` catches `RuntimeError` and explains not to edit `.lore/` manually, while `verify.py` converts store/remote CLI failures into structured JSON `status: "fail"` with redacted secrets.
- **End-to-end game demo (`demo/`):** `create_starfield_demo.py`, `run_demo.ps1`, and `run_demo.sh` let anyone verify the complete workflow—fresh wheel install, live `git2lore fetch-lore`, preflight refusal, offline migration with `--archive-excluded`, independent `verify`, source SHA-256 immutability, game self-test before/after, and native Lore `v0.3.0` commit—without needing a pre-existing game project or Lore server.
