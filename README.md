# git2lore

git2lore recreates a selected Git history in a new, local, offline [Lore](https://github.com/EpicGames/lore) repository—with zero third-party runtime dependencies in its core package and independent revision-by-revision verification through the standalone Lore CLI.

> **Status (`0.1.0a1`):** Offline migration and independent verification are validated on Windows x64 and Ubuntu 24.04 x64 (pinned to Lore `0.16.0`). Remote server migration (`--remote-url`) is **experimental** due to upstream `loreserver 0.16.0` crash-durability limitations ([`EpicGames/lore#290`](https://github.com/EpicGames/lore/issues/290), [`EpicGames/lore#289`](https://github.com/EpicGames/lore/issues/289)). macOS is deferred and untested.

Keep your source Git repository intact: `git2lore` never modifies it, refuses unsupported Git features instead of dropping them silently, and records any explicitly excluded tags, notes, signatures, or non-branch refs.

## Try the reproducible game demo (`Starfield Dodger`)

No game project, Lore repository, or Lore server required. Run our self-contained, copyright-free game demo to see `git2lore` install from the wheel, download the pinned Lore CLI, migrate a multi-branch/LFS repository, verify every revision, prove source immutability, and continue native development in Lore:

- Windows PowerShell: `.\demo\run_demo.ps1 -WheelPath .\dist\git2lore-0.1.0a1-py3-none-any.whl`
- Ubuntu / Linux Bash: `./demo/run_demo.sh --wheel ./dist/git2lore-0.1.0a1-py3-none-any.whl`

Use the wheel attached to the GitHub release, or build one locally from a checkout first with `python -m build --wheel`.

See [`demo/README.md`](demo/README.md) and captured outputs in [`demo/evidence/`](demo/evidence/).

![Starfield Dodger git2lore demo capture](demo/evidence/starfield_demo.gif)

## Requirements

- Python 3.12 or newer and Git 2.43 or newer on `PATH`.
- For `migrate`: the Lore Python SDK `lore-vcs==0.16.0`, installed by the `lore` extra. Its Linux wheels need glibc 2.39 or newer.
- For `verify`, `migrate --resume`, and `--remote-url`: the standalone Lore CLI, build `0.16.0+3224`, from the [Lore v0.16.0 release](https://github.com/EpicGames/lore/releases/tag/v0.16.0). Run `git2lore fetch-lore --output <new-path>` (works from a wheel install, sdist, or source checkout) to download it and verify its pinned SHA-256.

macOS has not been validated.

## Installation

Always install inside a dedicated Python 3.12 virtual environment. On Windows, prefer the `py -3.12` launcher (because bare `python` on `PATH` may point to an older Python installation).

Windows (PowerShell):

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install "./git2lore-0.1.0a1-py3-none-any.whl[lore]"
git2lore --version
git2lore fetch-lore --output .\lore.exe
```

Linux (bash):

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install "./git2lore-0.1.0a1-py3-none-any.whl[lore]"
git2lore --version
git2lore fetch-lore --output ./lore
```

For disposable local server testing, `git2lore fetch-lore --server --output <new-path>` downloads the pinned SHA-256-verified `loreserver 0.16.0` binary (the legacy `python scripts/fetch_lore.py` wrapper remains available in source checkouts and sdists).

## Usage

```text
git2lore preflight --source <git-repo> --tip main --all-branches
git2lore migrate   --source <git-repo> --tip main --output <new-dir> --all-branches --archive-excluded --exclude-tags
git2lore verify    --source <git-repo> --tip main --output <new-dir> --lore <lore-cli> --all-branches --archive-excluded --exclude-tags
```

`--source` is the repository root (a worktree root or a bare repository). `--output` must be a new path outside the repository, its Git directories, its worktrees and its Git LFS storage. `preflight` performs every source check in one pass—listing all detected exclusions and unsupported conditions together with suggested flags—and prints the plan as JSON without writing anything. Use the resolved commit ID it reports as `--tip` to pin the same input in later runs.

`migrate` writes `plan.json`, then `lore/` (the Lore repository), and finally `mapping.json`, which maps each Git commit to its Lore revision. `verify` works on a temporary copy of the Lore store and prints a JSON report. It exits with status 1 if any revision, path, byte, mode, metadata entry, branch tip or mapping entry differs—and explains when a destination branch has advanced past the migrated revision with native Lore commits. Pass the same selection options (`--tip`, `--all-branches`, `--include-remote`, `--exclude-tags`, `--exclude-notes`, `--exclude-signatures`, `--exclude-other-refs`, `--archive-excluded`) to all three commands. Linear mode migrates one selected tip and refuses a repository that has more than one local branch, so another branch cannot be dropped unnoticed. Use `--all-branches` to migrate every local branch.

### Local versus remote-tracking branches

A fresh `git clone` typically creates only one local branch (for example `main` or `master`), leaving other upstream branches under `refs/remotes/origin/*`. You have three explicit choices:

- **Migrate them read-only without modifying Git:** pass `--all-branches --include-remote origin` (and `--exclude-other-refs` for `origin/HEAD` or other refs). git2lore includes every non-symbolic `refs/remotes/origin/<branch>` alongside local branches, refuses divergent local/remote tips or name collisions, and leaves the source Git repository unchanged.
- **Create local tracking branches first:** run `git branch <name> origin/<name>` in the clone if you prefer to choose individual branches locally.
- **Omit them explicitly:** pass `--exclude-other-refs` to record their names and target IDs in `plan.json` and `mapping.json`.

To continue an interrupted migration, rerun `migrate` with the same options plus `--resume --lore <lore-cli>`. Resume verifies the revisions already written before appending and preserves their Lore IDs. If the plan exists and the Lore directory is empty, it can initialize the store and continue. A changed plan or divergent store is refused. If the store was partially initialized and cannot be read, keep the directory for diagnosis and start again with a fresh `--output`.

### Offline vs. remote migration (experimental)

| Mode | Recommended? | Durability & verification notes |
| --- | --- | --- |
| **Offline local (`migrate` → `verify`)** | **Yes (primary)** | Writes 100% of historical revision bytes into a self-contained local Lore store. Unaffected by server flush delays or thin-clone missing history (`EpicGames/lore#251`). |
| **Remote server (`--remote-url`)** | **Experimental** | Writes and verifies the full graph locally before pushing, then verifies via a fresh remote clone. Upstream `loreserver 0.16.0` can lose acknowledged pushes/repositories if killed before `flush_delay_seconds` elapses ([`EpicGames/lore#290`](https://github.com/EpicGames/lore/issues/290), [`EpicGames/lore#289`](https://github.com/EpicGames/lore/issues/289)). Keep the verified local output as your durable copy. |

Pass `--remote-url <url>` (for example `grpcs://127.0.0.1:50051/my-repo`) and `--lore <lore-cli>` to `migrate` to create a fresh remote-bound Lore repository, write and independently verify the complete graph locally before any push, and publish each branch without `--force`. Supported URL schemes are `lore`, `lores`, `grpc` and `grpcs` (empirically supported by `lore 0.16.0+3224`); embedded credentials, query/fragment components and multi-segment paths are refused. Existing remote repositories and divergent remote branches are refused without overwriting.

Authentication and TLS settings are supplied without placing secret values on the command line or writing them into `plan.json` or `mapping.json`:

- **TLS trust bundle:** `--ca-cert <pem-file>` (or `SSL_CERT_FILE`) configures trusted CA certificates for `grpcs://` and `lores://` connections.
- **Tokens and rotation:** set `LORE_ACCESS_TOKEN` / `LORE_IDENTITY_TOKEN`, or pass `--access-token-file <path>` / `--identity-token-file <path>`. Sending tokens over plaintext `grpc://` or `lore://` to non-loopback hosts is refused. Active token values are redacted from error output. Token files are proactively re-read before each branch push and on auth errors (`errorCode` 16/17), retrying only when the file contents changed.
- **Transient retries:** `--remote-retries N` (default `3`) and `--remote-retry-delay SECONDS` (default `1.0`) apply bounded exponential backoff (capped at `10.0` s) to transient transport errors while never retrying permanent errors, TLS failures or destination conflicts. On push retry, `migrate` re-checks remote branch state to skip branches that landed before a disconnect.
- **Identity, mode and isolated OIDC login:** optional `--identity <name>` and `--auth-mode auto|grpc|oidc` (or `LORE_AUTH_MODE`). Credentials stored by `lore auth login` can be reused by both CLI and SDK; for headless/isolated runs without touching OS keyrings, set `LORE_AUTH_STORE=fallback` and `LORE_AUTH_PATH=<private-path>` (issued JWTs must include a `root_domains` claim matching the server host). Client-certificate mTLS is not supported by Lore `0.16.0` CLI/SDK (`verify_client_certs` is server-internal only).

Non-loopback cross-OS `grpcs://` and `lores://` TLS+JWT migration and verification have been validated between Windows x64 and Ubuntu 24.04 x64 (WSL2) using synthetic certificates and tokens; external production servers and public WebPKI CAs remain untested.

To verify against the server using a fresh independent clone (never reading the writer's local `lore/` directory), pass the same `--remote-url` (and TLS/auth options if needed) to `verify`:

```text
git2lore migrate --source <git-repo> --tip main --output <new-dir> --lore <lore-cli> \
  --remote-url grpcs://127.0.0.1:50051/my-repo --ca-cert ./ca.pem --access-token-file ./token.txt --progress
git2lore verify  --source <git-repo> --tip main --output <new-dir> --lore <lore-cli> \
  --remote-url grpcs://127.0.0.1:50051/my-repo --ca-cert ./ca.pem --access-token-file ./token.txt --progress
```

Pass `--progress` to emit throttled stage updates to `stderr` while keeping `stdout` pure JSON (automatic on interactive TTYs), or `--quiet` to suppress them.

To resume an interrupted local write or interrupted branch push, rerun `migrate` with the same options plus `--resume`. Only remote branches that are empty or already at the exact target revision are skipped or updated. To download the pinned `loreserver` binary (`0.16.0`) for disposable local testing, run `git2lore fetch-lore --server --output <new-path>`.

## What is migrated

| Git feature | Behavior |
| --- | --- |
| Linear history ending at `--tip` | Migrated to Lore branch `main` |
| `--all-branches`: every local branch tip and its ancestors | Migrated with original branch names, shared-tip aliases and exact two-parent merge order. Merged lines whose branch was deleted get internal `git2lore-<commit>` branches |
| Regular files (`100644`) and executable files (`100755`) | Migrated with Lore modes `0o644` and `0o755`, including mode-only changes. Windows has no executable bit, so a Windows checkout of the Lore repository does not mark the files executable, but the mode is still stored |
| Directories, empty files, binary contents | Migrated byte for byte, including a file replaced by a directory or the reverse |
| Case-only file and directory renames | Recreated with native Lore tree moves. Contents and modes can change in the same revision |
| Commit message, author, committer, both dates and UTC offsets, original commit ID | Lore `message`, `created-by`, `committed-by` and timestamp (committer time in milliseconds), plus `git-commit`, `git-author` and `git-committer` metadata holding the raw headers |
| Git LFS v1 pointers whose payload is in the local LFS cache (including `lfs.storage`) | The payload is migrated after size and SHA-256 checks. The pointer is recorded in `mapping.json`. git2lore never fetches from the network |

## What is refused or excluded

git2lore checks the whole selected history before it creates any output, and stops with an explanation when it finds any of the following:

- Symbolic links (`120000`) and submodules (`160000`).
- Commits with headers other than `tree`, `parent`, `author` and `committer`, such as `encoding` and `mergetag`. Signed commits are refused unless excluded, as described below.
- Merges in linear mode, octopus merges (three or more parents), and in `--all-branches` mode, more than one root commit.
- Shallow clones, `info/grafts` and `refs/replace/*`.
- Non-UTF-8 paths or metadata, names that are invalid or reserved on Windows, `.git` or `.lore` path components, case-insensitive path collisions and Unicode normalization-only renames.
- Missing or corrupt LFS payloads and LFS pointer extensions.
- **Git tags (`refs/tags/*`) and Git notes (`refs/notes/*`).** Lore `0.16.0` has no tag or notes concept, so they cannot be migrated. git2lore refuses a repository that has any, unless you pass `--exclude-tags` and/or `--exclude-notes`. With those options, every excluded ref name and the object it pointed to are recorded under `excluded_refs` in the preflight output, `plan.json` and `mapping.json`. `verify` checks that the record still matches the source. Commit messages never include note text.
- **Signed commits (`gpgsig` and `gpgsig-sha256` headers),** including the merge commits GitHub creates from its web interface. A Git signature covers the exact Git commit object, which Lore does not reproduce, so it cannot be carried over meaningfully. git2lore refuses signed commits unless you pass `--exclude-signatures`. The signed commits are then migrated without their signatures and listed under `excluded_signatures` in the preflight output, `plan.json` and `mapping.json`. Each Lore revision still holds the original commit ID in `git-commit`, so the signature can be checked in the Git repository. `verify` independently finds the signed commits again and checks the list.
- **Other refs,** including remote-tracking branches (`refs/remotes/*`), the stash (`refs/stash`), `refs/pull/*`, and root refs such as `ORIG_HEAD` and `FETCH_HEAD`. These are refused unless you pass `--exclude-other-refs`. With that option, the ref names and target IDs are recorded under `excluded_refs` together with any excluded tags and notes. A single target is a string. Multiple `FETCH_HEAD` or `MERGE_HEAD` targets are stored as an ordered list. `verify` and `--resume` check that the record still matches the source.
- **Detached worktrees** whose HEAD commit is outside the selected graph. Give the commit a branch and use `--all-branches`, select that commit directly when it is linear, or explicitly exclude it with `--exclude-other-refs`. Excluded targets are recorded under `detached HEAD`. A detached HEAD already in the selected graph needs no exclusion.
- **Optional non-native archival sidecar (`--archive-excluded`):** pass `--archive-excluded` to `migrate` to save excluded refs and signed commit objects losslessly into `<output>/excluded-archive/` (`README.txt`, `objects/<oid>.raw`, `excluded-refs.bundle` for commit-ish `refs/*`, and `manifest.json` with `native_lore_history: false` and SHA-256 digests). This sidecar is strictly separate from native Lore history and is never created empty when nothing was excluded. Pass `--archive-excluded` to `verify` to enforce exact manifest, raw-object, bundle and extra-file checks. Toggling `--archive-excluded` during `--resume` is refused.

Not migrated, and not treated as history: reflogs, hooks, configuration, the index and uncommitted working-tree changes. git2lore reads committed Git objects only.

## Resource use

Payloads larger than 8 MiB are streamed through temporary files and Lore's file-backed upload. During migration, repeated Git blob IDs reuse the stored Lore address, `revision_tree_add` calls are batched per directory depth, and small non-LFS blobs (up to 8 MiB each, 16 MiB per batch) are prefetched via `git cat-file --batch`. `verify` batches uncached Git blob reads and hashes the batch in chunks, and for offline histories of 8 or more commits reuses an isolated ephemeral `lore service` session on a private temporary socket (falling back cleanly to per-command execution if startup fails, and always stopping the service on exit). It needs temporary disk space for a copy of the Lore store (or a fresh clone for `--remote-url`), the largest materialized snapshot and one blob batch. Git and Lore CLI calls time out after 60 seconds by default. Pass `--command-timeout <seconds>` to raise the limit for a large repository or slow storage. A timed-out run retains partial output for diagnosis or `--resume`.

## Development

From a checkout with the `lore` extra installed:

```text
git2lore fetch-lore --output <new-cli-path>
git2lore fetch-lore --server --output <new-server-path>
GIT2LORE_LORE_CLI=<new-cli-path> GIT2LORE_LORE_SERVER=<new-server-path> python -B -m unittest discover -s tests -v
python -B experiments/phase0/test_phase0.py --lore <new-cli-path>
```

Set `GIT2LORE_STRESS=1` to enlarge the large-payload test to a 64 MiB Git blob, a 48 MiB LFS payload and over a thousand paths. The integration tests create disposable repositories and fingerprint them to show that the Git source and finished Lore output are not modified. `RELEASING.md`, `LEARNING.md` and `experiments/phase0/README.md` in the source distribution describe the release checks, the code paths and the original feasibility experiment.

Source and issues: [github.com/Mahdizaied1/git2lore](https://github.com/Mahdizaied1/git2lore).

See [`CHANGELOG.md`](CHANGELOG.md), [`CONTRIBUTING.md`](CONTRIBUTING.md), [`SECURITY.md`](SECURITY.md), and [`demo/README.md`](demo/README.md) for release history, contribution rules, security reporting, and the reproducible game demo.

## Acknowledgments

`git2lore` was designed, directed, and validated by Mahdi Zaied with AI-assisted development, testing, and code auditing using **Codex**, **Antigravity**, and **Cursor**.

## License

MIT, copyright Mahdi Zaied. Lore and `lore-vcs` are separate projects by Epic Games, distributed under their own licenses. git2lore is not affiliated with or endorsed by Epic Games.
