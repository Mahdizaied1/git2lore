# git2lore

[![CI](https://github.com/Mahdizaied1/git2lore/actions/workflows/checks.yml/badge.svg)](https://github.com/Mahdizaied1/git2lore/actions/workflows/checks.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://github.com/Mahdizaied1/git2lore/blob/main/LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](https://github.com/Mahdizaied1/git2lore/blob/main/pyproject.toml)
[![Status: Alpha (0.1.0a1)](https://img.shields.io/badge/Status-Alpha%20(0.1.0a1)-orange.svg)](https://github.com/Mahdizaied1/git2lore/blob/main/CHANGELOG.md)

**Verified, offline Git-to-[Lore](https://github.com/EpicGames/lore) history migration with zero third-party runtime dependencies in its core package.**

`git2lore` recreates your selected Git history inside a new local Lore repository while leaving the source Git repository completely untouched. It refuses unsupported Git features instead of dropping them silently, and independently verifies every migrated revision through the standalone Lore CLI.

> **Status (`0.1.0a1`):** Offline migration and independent verification are validated on Windows x64 and Ubuntu 24.04 x64 (pinned to Lore `0.16.0`). Remote server migration (`--remote-url`) is **experimental** due to upstream `loreserver 0.16.0` crash-durability limitations ([`EpicGames/lore#290`](https://github.com/EpicGames/lore/issues/290), [`EpicGames/lore#289`](https://github.com/EpicGames/lore/issues/289)). macOS is deferred and untested.

## Key capabilities

- **Native branch preservation:** Migrates every local branch (`--all-branches`), shared-tip aliases, optional read-only remote-tracking branches (`--include-remote`), and internal `git2lore-<commit>` lines for deleted merged branches.
- **Ordered two-parent merges:** Recreates native Lore merge revisions with exact first- and second-parent ordering.
- **Offline Git LFS resolution:** Resolves Git LFS v1 pointers from the local LFS cache (including `lfs.storage`), verifies size and SHA-256 digests, and records pointer provenance in `mapping.json` without network fetches.
- **Offline-first migration:** Writes 100% of historical bytes into a self-contained local Lore store, streaming payloads larger than 8 MiB through temporary files.
- **Independent verification:** `git2lore verify` reads a temporary copy of the Lore store using the standalone Lore CLI (`0.16.0+3224`)—checking every revision, parent chain, branch tip, path, byte, executable mode, metadata header, LFS payload, and optional sidecar.
- **Fail-closed safety & lossless sidecar:** Refuses unsupported features explicitly and records excluded tags, notes, signatures, or non-branch refs—with optional lossless archival under `excluded-archive/` (`--archive-excluded`).

## How it works

```text
+---------------------------+        +-----------------------------------+
|  Source Git Repository    |        |  Output Directory (new path)      |
|  (read-only, unchanged)   |        |                                   |
+-------------+-------------+        |  - plan.json                      |
              |                      |  - lore/  (native Lore store)     |
              | 1. preflight         |  - mapping.json (Git <-> Lore)    |
              | 2. migrate           |  - excluded-archive/ (optional)   |
              v                      +-----------------+-----------------+
+---------------------------+                          ^
|         git2lore          |  writes via              |
|  (preflight -> migrate)   +--------------------------+
|   uses lore-vcs 0.16.0    |                          |
+-------------+-------------+                          |
              |                                        |
              | 3. verify (temp copy via standalone    |
              |    Lore CLI 0.16.0+3224)               |
              +----------------------------------------+
                                 |
                                 v
                  JSON verification report (pass/fail)
```

## Quick start

### Requirements

- Python 3.12+ and Git 2.43+ on `PATH`.
- `lore-vcs==0.16.0` (installed by the `[lore]` extra; Linux wheels require glibc 2.39+).
- Standalone Lore CLI `0.16.0+3224` (downloaded and SHA-256-verified by `git2lore fetch-lore`).

### 1. Install in a Python 3.12 virtual environment

Use the wheel from the GitHub release, or build one from a checkout with `python -m build --wheel`. On Windows, prefer `py -3.12` so an older `python` on `PATH` is not selected.

Windows (PowerShell):

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install "./git2lore-0.1.0a1-py3-none-any.whl[lore]"
git2lore --version
git2lore fetch-lore --output .\lore.exe
```

Linux (Bash):

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install "./git2lore-0.1.0a1-py3-none-any.whl[lore]"
git2lore --version
git2lore fetch-lore --output ./lore
```

### 2. Preflight, migrate, and verify

```text
git2lore preflight --source <git-repo> --tip main --all-branches
git2lore migrate   --source <git-repo> --tip main --output <new-dir> --all-branches --archive-excluded --exclude-tags
git2lore verify    --source <git-repo> --tip main --output <new-dir> --lore <lore-cli> --all-branches --archive-excluded --exclude-tags
```

- `--source` is a worktree root or bare repository; `--output` must be a new path outside the source repository, its Git dirs, worktrees, and LFS storage.
- `preflight` checks the entire selected history without writing anything and prints the plan plus any exclusions or unsupported conditions as JSON.
- `migrate` writes `plan.json`, `lore/`, and `mapping.json` (plus optional `excluded-archive/`).
- `verify` exits `0` only if every revision, path, byte, mode, metadata entry, branch tip, and mapping entry matches—and exits `1` on any mismatch or native branch advancement.
- Pass identical selection and exclusion flags to all three commands. Use `--progress` for stderr stage updates or `--quiet` to suppress them.

## Try the authentic demo (`Starfield Dodger`)

No game project, Lore repository, or Lore server required. Our self-contained, copyright-free Python demo installs `git2lore` from the wheel, downloads the pinned Lore CLI, migrates a multi-branch/LFS repository, verifies every revision, proves source immutability, and commits a new feature (`v0.3.0`) natively in Lore:

- Windows (PowerShell): `.\demo\run_demo.ps1 -WheelPath .\dist\git2lore-0.1.0a1-py3-none-any.whl`
- Ubuntu / Linux (Bash): `./demo/run_demo.sh --wheel ./dist/git2lore-0.1.0a1-py3-none-any.whl`

![Starfield Dodger git2lore demo capture](https://raw.githubusercontent.com/Mahdizaied1/git2lore/main/demo/evidence/starfield_demo.gif)

See [`demo/README.md`](https://github.com/Mahdizaied1/git2lore/blob/main/demo/README.md) and captured outputs in [`demo/evidence/`](https://github.com/Mahdizaied1/git2lore/tree/main/demo/evidence).

## Supported vs. unsupported at a glance

| Migrated natively | Refused or explicitly excludable |
| --- | --- |
| Linear history (`--tip`) or all local branches (`--all-branches`) | Symlinks (`120000`), submodules (`160000`) |
| Optional read-only remote-tracking branches (`--include-remote`) | Octopus merges (3+ parents), multi-root graphs, merges in linear mode |
| Exact two-parent merge order and shared-tip aliases | Shallow clones, `info/grafts`, `refs/replace/*` |
| Regular (`100644`) & executable (`100755`) modes, case-only renames, file↔directory replacements | Non-UTF-8 paths/metadata, Windows-invalid names, `.git`/`.lore` segments, case/Unicode-norm collisions |
| Author/committer metadata, dates/UTC offsets, raw headers, `git-commit` ID | Tags, notes, GPG signatures, other refs, detached worktrees *(excludable via flags & optional `--archive-excluded` sidecar)* |
| Local Git LFS v1 payloads (size & SHA-256 verified) | Missing/corrupt LFS payloads, LFS pointer extensions |

Full details—including local vs. remote-tracking branch options and the `--archive-excluded` sidecar layout—live in [`docs/compatibility.md`](https://github.com/Mahdizaied1/git2lore/blob/main/docs/compatibility.md).

## Offline vs. remote migration & recovery

| Mode | Recommended? | Notes |
| --- | --- | --- |
| **Offline local** | **Yes (primary)** | Self-contained store; unaffected by server flush delays or thin clones ([`EpicGames/lore#251`](https://github.com/EpicGames/lore/issues/251)). |
| **Remote (`--remote-url`)** | **Experimental** | Verifies locally before pushing and checks via fresh clone; keep local output as durable copy ([`EpicGames/lore#290`](https://github.com/EpicGames/lore/issues/290), [`EpicGames/lore#289`](https://github.com/EpicGames/lore/issues/289)). See [`docs/remote-migration.md`](https://github.com/Mahdizaied1/git2lore/blob/main/docs/remote-migration.md). |

**Interrupted migrations:**
- **Stopped before or after Lore initialization** (e.g., flushed revisions, pending aliases, or interrupted remote pushes): rerun `migrate` with the exact same options plus `--resume --lore <lore-cli>`. Already-persisted revisions are verified and preserved.
- **Failed initialization or damaged `.lore/` store** (e.g., OS kill mid-`repository_create` before Lore writes its anchor branch, or truncated store files): `git2lore` refuses safely without touching `.lore/`. Keep the directory for diagnosis and **start a fresh migration with a new `--output` directory**.

See [`docs/recovery.md`](https://github.com/Mahdizaied1/git2lore/blob/main/docs/recovery.md) for the full recovery matrix, verified test coverage, and resource tuning.

## Documentation

| Guide | What it covers |
| --- | --- |
| [`docs/compatibility.md`](https://github.com/Mahdizaied1/git2lore/blob/main/docs/compatibility.md) | Full migration matrix, remote-tracking branches, exclusions, `--archive-excluded` sidecar |
| [`docs/recovery.md`](https://github.com/Mahdizaied1/git2lore/blob/main/docs/recovery.md) | `--resume` semantics, failed-init fresh-start rules, recovery tests, performance tuning |
| [`docs/remote-migration.md`](https://github.com/Mahdizaied1/git2lore/blob/main/docs/remote-migration.md) | Experimental `--remote-url`, TLS/CA, token rotation, OIDC, retries, `loreserver` testing |
| [`demo/README.md`](https://github.com/Mahdizaied1/git2lore/blob/main/demo/README.md) | Reproducible `Starfield Dodger` game migration demo & evidence |
| [`LEARNING.md`](https://github.com/Mahdizaied1/git2lore/blob/main/LEARNING.md) | Architecture walkthrough and code paths |
| [`CHANGELOG.md`](https://github.com/Mahdizaied1/git2lore/blob/main/CHANGELOG.md) | Release history |
| [`CONTRIBUTING.md`](https://github.com/Mahdizaied1/git2lore/blob/main/CONTRIBUTING.md) | Contribution guidelines |
| [`SECURITY.md`](https://github.com/Mahdizaied1/git2lore/blob/main/SECURITY.md) | Vulnerability reporting policy |
| [`RELEASING.md`](https://github.com/Mahdizaied1/git2lore/blob/main/RELEASING.md) | Release build and validation checklist |

## Development

From a checkout with the `[lore]` extra installed:

```text
git2lore fetch-lore --output <new-cli-path>
git2lore fetch-lore --server --output <new-server-path>
GIT2LORE_LORE_CLI=<new-cli-path> GIT2LORE_LORE_SERVER=<new-server-path> python -B -m unittest discover -s tests -v
python -B experiments/phase0/test_phase0.py --lore <new-cli-path>
```

Set `GIT2LORE_STRESS=1` to run the large-payload stress test (64 MiB Git blob, 48 MiB LFS payload, 1,000+ paths). Source and issues: [github.com/Mahdizaied1/git2lore](https://github.com/Mahdizaied1/git2lore).

## Acknowledgments

`git2lore` was designed, directed, and validated by Mahdi Zaied with AI-assisted development, testing, and code auditing using **Codex**, **Antigravity**, and **Cursor**.

## License

MIT, copyright Mahdi Zaied. Lore and `lore-vcs` are separate projects by Epic Games, distributed under their own licenses. `git2lore` is not affiliated with or endorsed by Epic Games.
