# Learn by building

The goal is to be able to explain, debug and maintain git2lore while delivering a small, independently verified MVP. The owner accepted Phase 0 as a feasibility experiment and authorized Phase 1 to begin with read-only Git preflight. Concepts are taught alongside the task that uses them.

For each task, explain the relevant concepts and decisions, show a practical repository example, and discuss the proposed implementation. Build the agreed component in small increments. Walk through the important code, tests and debugging steps. Check understanding and address gaps before moving to the next major component. Use disposable fixtures for exercises and checkpoint both progress and open learning questions. [Phase 0 setup and commands](experiments/phase0/README.md)

## Reference roadmap

Use Git internals and the Phase 0 limits during preflight. Bring in the Lore model, SDK, migration and metadata when connecting preflight to the writer. Cover standalone verification and negative tests alongside the readback component. The roadmap can also be followed in order for a deeper review.

| Module | What to learn | Source and practical work |
| --- | --- | --- |
| **1. How Git works internally** | Worktree, index, content-addressed object database, commits, parent links, trees, blobs, references, branches and `HEAD`. Explain why historical reads can use committed objects directly. | Trace `create_git_fixture`, `commit_ids` and `read_snapshot`. Follow `HEAD` to a commit and tree, then compare the blob IDs for a stable file and an edited file across history. [Git fixture](experiments/phase0/git_fixture.py) |
| **2. Lore architecture and its revision model** | Offline repository and instance, disk-backed content store, revision tree, branch tip, revision numbers and hashes. Trace the relationship between stored bytes, content addresses and tree nodes. | Draw the reference chain for a Lore file, then inspect a fixture branch and revision with the CLI. [Experiment guide](experiments/phase0/README.md) · [Lore writer](experiments/phase0/lore_writer.py) |
| **3. Lore SDK and native API** | Python package version versus native library build, typed arguments and events, handle lifetimes and the relationship between the Python API and the released C API. | Trace `require_sdk_version`, `one_event`, `open_tree` and `store_blob`. Run the one-file smoke test and identify where each handle closes. [Lore writer](experiments/phase0/lore_writer.py) · [Smoke test](experiments/phase0/smoke.py) |
| **4. The Phase 0 migration algorithm** | Enumerate the three commits from oldest to newest, read committed snapshots and metadata, diff consecutive path/byte maps, apply deletes, adds and edits on one open Lore tree, and commit each result. Track the Git-to-Lore mapping and source fingerprint. | Predict the operations for revisions 2 and 3. Run the migration and inspect `mapping.json`. [Migration entry point](experiments/phase0/migrate_fixture.py) · [Tree updates](experiments/phase0/lore_writer.py) |
| **5. Metadata preservation** | Git authors versus committers, raw identity headers, epoch seconds versus milliseconds, UTC offsets, complete messages and the original Git object ID. Explain the native timestamp and the custom metadata fields. | Compare one raw Git commit with Lore `revision info`. Account for both dates and offsets. [Git metadata parser](experiments/phase0/git_fixture.py) · [Decision log](DECISIONS.md#d-006--git-metadata-mapping-for-the-linear-fixture-accepted) |
| **6. Independent verification** | Discover history from the standalone Lore CLI, check parents and typed metadata, sync snapshots in a temporary copy, compare paths, raw bytes and regular-file modes, and cross-check the mapping and fingerprints. Identify the shared Git snapshot reader and the separate metadata extraction path. | Run the verifier and trace one result from the JSON report back to the Git and Lore reads. [Verifier](experiments/phase0/verify_fixture.py) · [CLI adapter](experiments/phase0/lore_cli.py) |
| **7. Positive and negative tests** | What the one-file smoke test proves, which behaviors the full positive test exercises, and how the negative test ensures misleading data fails verification. | Run both integration tests. Trace how the negative case changes persisted bytes and a message and supplies a wrong mapping entry. Diagnose one mismatch using the error text and verifier code. [Smoke test](experiments/phase0/smoke.py) · [Integration tests](experiments/phase0/test_phase0.py) |
| **8. Architectural limits and Phase 1 concepts** | Distinguish the three-commit Windows x64 fixture from general migration. Study linear-history selection, supported-input checks, unsupported Git modes and features, byte and path safety, isolated output, partial failures, resource limits and diagnostics. | Classify sample inputs as inside the evidence, unsupported by the probe, or still untested. Explain the scope and failure behavior of each proposed MVP component. [Project scope](PROJECT.md) · [Fixture limits](experiments/phase0/README.md#independent-verification) |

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

## P1-01 preflight walkthrough

The first increment of P1-01 checks the graph and tree entries for one explicitly selected Git tip. The CLI resolves the ref once and passes the pinned commit ID to the graph reader. A root has no parent, a linear commit has one, and a merge has multiple parents. The graph reader walks newest first so it can report the merge before encountering its divergent ancestors. The successful plan lists commits oldest first for a future writer. [CLI entry point](git2lore/__main__.py) · [Preflight implementation](git2lore/preflight.py)

Run these commands from the project checkout after creating `$lessonRepo` in the lab.

```powershell
py -3.12 -B -m git2lore preflight --source $lessonRepo --tip refs/heads/main
py -3.12 -B -m git2lore preflight --source $lessonRepo --tip 'HEAD~1'
```

The first command prints a JSON plan with three commit IDs and the second prints two. `check_tree()` reads each commit's NUL-delimited tree listing from `git ls-tree -r -t -z`. It accepts `040000` trees and `100644` regular-file blobs with UTF-8 paths. A rejection exits with status 1 and a diagnostic on stderr. The snapshot and metadata reader, blob and LFS checks, and Lore writing and verification are separate work for later increments. [Tree checks](git2lore/preflight.py) · [Phase 0 fixture reader](experiments/phase0/git_fixture.py)

The historical executable-mode test gives you a focused debugging example.

```powershell
py -3.12 -B -m unittest discover -s tests -v -k test_rejects_unsupported_mode_even_when_restored_at_tip
```

The test creates an executable `stable.txt` in one commit and restores the regular mode in the next. The reported commit and path lead to the failing tree entry. On a repository with a diagnostic like this, use `git -C $lessonRepo ls-tree -r <commit> -- <path>` with the reported source, commit and path to inspect the mode. [Preflight tests](tests/test_preflight.py)

1. Why can preflight reject a history even when the tip contains only supported file modes?
2. What does a successful plan establish about the Git history? What would independent verification still need to establish after a migration?

## Teaching handoff

- **Covered so far** The Git object lab and read-only preflight are available. The owner has approved and received the first implementation slice. Owner exercise observations and comprehension answers are pending.
- **Resume here** Review the two preflight walkthrough questions with the owner. Connect their answers to the historical-mode test. Then discuss the next P1-01 component and explain the snapshot, metadata and byte checks it would need before writing to Lore.
- **Learning progress** Track demonstrated understanding and open questions at each component checkpoint. The long-term goal is for the owner to trace a run and diagnose a verification failure.
