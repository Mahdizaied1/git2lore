# Compatibility, Branch Selection, Exclusions & Archival Sidecar

This reference documents exactly what `git2lore` migrates natively into [Lore](https://github.com/EpicGames/lore), how branch selection works, what is refused or explicitly excludable, and how the optional lossless archival sidecar works.

## What is migrated natively

| Git feature | Behavior |
| --- | --- |
| Linear history ending at `--tip` | Migrated to Lore branch `main` |
| `--all-branches`: every local branch tip and its ancestors | Migrated with original branch names, shared-tip aliases and exact two-parent merge order. Merged lines whose branch was deleted get internal `git2lore-<commit>` branches |
| Regular files (`100644`) and executable files (`100755`) | Migrated with Lore modes `0o644` and `0o755`, including mode-only changes. Windows has no executable bit, so a Windows checkout of the Lore repository does not mark the files executable, but the mode is still stored |
| Directories, empty files, binary contents | Migrated byte for byte, including a file replaced by a directory or the reverse |
| Case-only file and directory renames | Recreated with native Lore tree moves. Contents and modes can change in the same revision |
| Commit message, author, committer, both dates and UTC offsets, original commit ID | Lore `message`, `created-by`, `committed-by` and timestamp (committer time in milliseconds), plus `git-commit`, `git-author` and `git-committer` metadata holding the raw headers |
| Git LFS v1 pointers whose payload is in the local LFS cache (including `lfs.storage`) | The payload is migrated after size and SHA-256 checks. The pointer is recorded in `mapping.json`. `git2lore` never fetches from the network |

Linear mode migrates one selected tip and refuses a repository that has more than one local branch, so another branch cannot be dropped unnoticed. Use `--all-branches` to migrate every local branch.

## Local versus remote-tracking branches

A fresh `git clone` typically creates only one local branch (for example `main` or `master`), leaving other upstream branches under `refs/remotes/origin/*`. You have three explicit choices:

- **Migrate them read-only without modifying Git:** pass `--all-branches --include-remote origin` (and `--exclude-other-refs` for `origin/HEAD` or other refs). `git2lore` includes every non-symbolic `refs/remotes/origin/<branch>` alongside local branches, refuses divergent local/remote tips or name collisions, and leaves the source Git repository unchanged.
- **Create local tracking branches first:** run `git branch <name> origin/<name>` in the clone if you prefer to choose individual branches locally.
- **Omit them explicitly:** pass `--exclude-other-refs` to record their names and target IDs in `plan.json` and `mapping.json`.

## What is refused or excluded

`git2lore` checks the whole selected history before it creates any output, and stops with an explanation when it finds any of the following:

- Symbolic links (`120000`) and submodules (`160000`).
- Commits with headers other than `tree`, `parent`, `author` and `committer`, such as `encoding` and `mergetag`. Signed commits are refused unless excluded, as described below.
- Merges in linear mode, octopus merges (three or more parents), and in `--all-branches` mode, more than one root commit.
- Shallow clones, `info/grafts` and `refs/replace/*`.
- Non-UTF-8 paths or metadata, names that are invalid or reserved on Windows, `.git` or `.lore` path components, case-insensitive path collisions and Unicode normalization-only renames.
- Missing or corrupt LFS payloads and LFS pointer extensions.
- **Git tags (`refs/tags/*`) and Git notes (`refs/notes/*`).** Lore `0.16.0` has no tag or notes concept, so they cannot be migrated. `git2lore` refuses a repository that has any, unless you pass `--exclude-tags` and/or `--exclude-notes`. With those options, every excluded ref name and the object it pointed to are recorded under `excluded_refs` in the preflight output, `plan.json` and `mapping.json`. `verify` checks that the record still matches the source. Commit messages never include note text.
- **Signed commits (`gpgsig` and `gpgsig-sha256` headers),** including the merge commits GitHub creates from its web interface. A Git signature covers the exact Git commit object, which Lore does not reproduce, so it cannot be carried over meaningfully. `git2lore` refuses signed commits unless you pass `--exclude-signatures`. The signed commits are then migrated without their signatures and listed under `excluded_signatures` in the preflight output, `plan.json` and `mapping.json`. Each Lore revision still holds the original commit ID in `git-commit`, so the signature can be checked in the Git repository. `verify` independently finds the signed commits again and checks the list.
- **Other refs,** including remote-tracking branches (`refs/remotes/*`), the stash (`refs/stash`), `refs/pull/*`, and root refs such as `ORIG_HEAD` and `FETCH_HEAD`. These are refused unless you pass `--exclude-other-refs`. With that option, the ref names and target IDs are recorded under `excluded_refs` together with any excluded tags and notes. A single target is a string. Multiple `FETCH_HEAD` or `MERGE_HEAD` targets are stored as an ordered list. `verify` and `--resume` check that the record still matches the source.
- **Detached worktrees** whose HEAD commit is outside the selected graph. Give the commit a branch and use `--all-branches`, select that commit directly when it is linear, or explicitly exclude it with `--exclude-other-refs`. Excluded targets are recorded under `detached HEAD`. A detached HEAD already in the selected graph needs no exclusion.

Not migrated, and not treated as history: reflogs, hooks, configuration, the index and uncommitted working-tree changes. `git2lore` reads committed Git objects only.

## Optional non-native archival sidecar (`--archive-excluded`)

Pass `--archive-excluded` to `migrate` to save excluded refs and signed commit objects losslessly into `<output>/excluded-archive/`:

- `README.txt` — explains that the sidecar is **not** native Lore history.
- `objects/<oid>.raw` — raw Git objects for excluded items.
- `excluded-refs.bundle` — Git bundle for commit-ish excluded `refs/*`.
- `manifest.json` — includes `native_lore_history: false` and SHA-256 digests for every archived artifact.

This sidecar is strictly separate from native Lore history and is never created empty when nothing was excluded. Pass `--archive-excluded` to `verify` to enforce exact manifest, raw-object, bundle and extra-file checks. Toggling `--archive-excluded` during `--resume` is refused.

Always pass the same selection and exclusion options (`--tip`, `--all-branches`, `--include-remote`, `--exclude-tags`, `--exclude-notes`, `--exclude-signatures`, `--exclude-other-refs`, `--archive-excluded`) to `preflight`, `migrate` and `verify`.
