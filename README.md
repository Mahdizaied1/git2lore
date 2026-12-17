# git2lore

git2lore recreates a selected linear Git history in a local, offline Lore repository. A separate verifier reads the result through the standalone Lore CLI and compares the revision graph, paths, file bytes, modes and metadata with Git.

## Run from the checkout

Use Python 3.12 or newer, Git, and `lore-vcs==0.16.0`. Verification requires the standalone Lore build `0.16.0+3224`. The [tested Windows setup](experiments/phase0/README.md#windows-x64-setup) installs the pinned tools into a disposable environment. [Official Lore release](https://github.com/EpicGames/lore/releases/tag/v0.16.0)

```powershell
& $probePy -B -m git2lore preflight --source $source --tip main
& $probePy -B -m git2lore migrate --source $source --tip main --output $run
& $probePy -B -m git2lore verify --source $source --tip main --output $run --lore $probeLore
```

`$source` is the Git repository root and `$run` is a new path outside the source's worktrees and Git directories. Inspect the JSON from `preflight` before migration. Use the resolved commit ID in later runs to pin the same input. `migrate` creates `lore/` and writes `mapping.json` when it has completed. A failed write can leave an incomplete destination. The verifier uses a temporary copy of the Lore store and reports mismatches in JSON with exit status 1.

This slice supports complete linear histories, portable UTF-8 paths, ordinary `100644` files, binary contents and empty files. It stores Git authors, committers, messages, dates and original commit IDs. The Lore timestamp is the committer instant in milliseconds. Custom metadata retains both identities, original timestamps and UTC offsets. Unsupported modes, Git LFS pointers, merges and extra commit headers are rejected by migration.

## Tests

```powershell
$env:GIT2LORE_LORE_CLI = $probeLore
& $probePy -B -m unittest discover -s tests -v
```

The integration cases require both the pinned SDK and `GIT2LORE_LORE_CLI`. They create disposable repositories and compare fingerprints to detect changes to the original Git and Lore directories. See the [study guide](LEARNING.md) for a small runnable example and the paths through the code.
