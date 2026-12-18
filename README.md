# git2lore

git2lore recreates a selected Git history (linear or multi-branch with two-parent merges and local Git LFS payloads) in a local, offline Lore repository. A separate verifier reads the result through the standalone Lore CLI and compares the revision graph, paths, file bytes, modes and metadata with Git.

## Run from the checkout

Use Python 3.12 or newer and Git. In a virtual environment, install with `python -m pip install '.[lore]'`. The `lore` extra installs `lore-vcs==0.16.0` for migrations. Verification and resume use standalone Lore build `0.16.0+3224`. `python -B scripts/fetch_lore.py --output <new-cli-path>` downloads and checksum-verifies the corresponding CLI. The [Phase 0 Windows setup](experiments/phase0/README.md#windows-x64-setup) defines the PowerShell variables used below. [Official Lore release](https://github.com/EpicGames/lore/releases/tag/v0.16.0)

```powershell
& $probePy -B -m git2lore preflight --source $source --tip main
& $probePy -B -m git2lore migrate --source $source --tip main --output $run
& $probePy -B -m git2lore verify --source $source --tip main --output $run --lore $probeLore
```

`$source` is the Git repository root and `$run` is a new path outside the source's worktrees and Git directories. Inspect the JSON from `preflight` before migration. Use the resolved commit ID in later runs to pin the same input. `migrate` records `plan.json`, creates `lore/` and writes `mapping.json` when it has completed. The verifier uses a temporary copy of the Lore store and reports mismatches in JSON with exit status 1.

To continue an interrupted migration, rerun `migrate` with the same inputs, `--resume`, and `--lore $probeLore`. Resume independently verifies the persisted prefix before appending and retains the existing Lore revision IDs. It refuses a changed plan or divergent Lore output. If interruption damaged the store during initialization or a storage write, keep the failed directory for diagnosis and use a fresh destination.

Payloads above 8 MiB use temporary files and Lore's file-backed upload. Verification needs temporary disk space for a copy of the Lore store and the largest materialized snapshot. The CLI writes the fresh destination and its own temporary files. Source files, refs, index and LFS cache are read-only inputs.

The default mode supports complete linear histories, portable UTF-8 paths, ordinary `100644` files, binary contents and empty files. It stores Git authors, committers, messages, dates and original commit IDs. The Lore timestamp is the committer instant in milliseconds. Custom metadata retains both identities, original timestamps and UTC offsets.

Pass `--all-branches` to `preflight`, `migrate`, and `verify` to include all local Git branch tips and their ancestors. In this mode `--tip` must identify a local branch tip. Two-parent merges retain the order of the original parents. The mapping records the original named branch tips. Lore creates internal branches for merged lines whose Git refs were deleted. Histories with multiple roots, octopus merges, unsupported file modes, extra commit headers and path collisions are refused by `preflight` and `migrate`.

Standard Git LFS pointers resolve to payloads already in the local Git LFS cache, including a configured `lfs.storage` directory. Migration checks each payload's size and SHA-256 before creating output. `mapping.json` records pointer provenance. The verifier checks actual Lore bytes against the source pointer, so it can run after the local payload has been removed. Missing payloads and pointer extensions fail explicitly. The tool works offline. [Git LFS pointer specification](https://github.com/git-lfs/git-lfs/blob/main/docs/spec.md)

## Tests

```powershell
$env:GIT2LORE_LORE_CLI = $probeLore
& $probePy -B -m unittest discover -s tests -v
```

The integration cases require both the pinned SDK and `GIT2LORE_LORE_CLI`. They create disposable repositories and compare fingerprints to detect changes to the original Git and Lore directories. See the [study guide](LEARNING.md) for a small runnable example and the paths through the code.

The [release preparation guide](RELEASING.md) records packaging commands, the platform matrix and release gates.
