# Changelog

All notable changes to `git2lore` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versioning follows [PEP 440](https://peps.python.org/pep-0440/).

## [0.1.0a1] — 2026-12-22 (Alpha)

### Added
- **Offline Git-to-Lore migration** (`git2lore migrate`) pinned to `lore-vcs==0.16.0` and standalone Lore CLI `0.16.0+3224`, supporting:
  - Linear history (`--tip`) and multi-branch graphs with exact two-parent merge order (`--all-branches`).
  - Read-only remote-tracking branch inclusion (`--all-branches --include-remote <remote>`) without modifying the source Git repository.
  - Exact regular (`100644`) and executable (`100755`) modes, empty files, binary payloads, file/directory replacements, and case-only file/directory renames.
  - Full Git metadata preservation (`message`, `created-by`, `committed-by`, committer timestamp, `git-commit`, `git-author`, `git-committer`).
  - Local Git LFS v1 pointer resolution with SHA-256 and size validation (never fetches from the network).
  - Chunked streaming for payloads over 8 MiB and batched `git cat-file --batch` / `storage_put` handling.
- **Independent verification** (`git2lore verify`) reading every migrated revision, path, byte, mode, parent chain, branch tip, metadata key, LFS object, and mapping entry through a separate copy of the Lore store (and ephemeral `lore service` session for histories of 8+ commits). Never relies solely on `lore repository verify`.
- **Single-pass preflight inspection** (`git2lore preflight`) reporting all detected exclusions and unsupported conditions together with suggested flags.
- **Explicit exclusion controls and lossless archival sidecar** (`--exclude-tags`, `--exclude-notes`, `--exclude-signatures`, `--exclude-other-refs`, `--archive-excluded`).
- **Interrupted migration recovery** (`migrate --resume --lore <lore-cli>`) with OS-released output lock, prefix verification, and non-destructive failure guidance.
- **Built-in pinned binary downloader** (`git2lore fetch-lore [--server] --output <path>`) with SHA-256 verification.
- **Experimental remote migration** (`--remote-url`, `--ca-cert`, `--identity`, `--auth-mode`, `--access-token-file`, `--identity-token-file`, `--remote-retries`, `--remote-retry-delay`) with local pre-push verification, secret redaction, token-file rotation, bounded retries on transient errors, and fresh independent remote clone verification. Marked experimental because upstream `loreserver 0.16.0` has known crash-durability limitations (`EpicGames/lore#290`, `EpicGames/lore#289`).
- **Reproducible game demo** (`demo/`): copyright-free `Starfield Dodger` game with Windows PowerShell and Ubuntu Bash scripts that install from the wheel, fetch the pinned Lore CLI, migrate, verify, confirm source immutability, and continue native Lore development.
- **Structured stderr progress reporting** (`--progress` / `--quiet`) keeping `stdout` pure JSON.

### Fixed
- Clean, actionable error reporting in `migrate --resume` when an interrupted or damaged `.lore/` store cannot be opened (e.g., upstream `EpicGames/lore#187` 0-byte `level.pending`), without mutating private `.lore/` files.
- Structured JSON `status: "fail"` responses (exit 1) with secret redaction in `verify` when Lore CLI fails on damaged offline stores, thin clones missing historical bytes (`EpicGames/lore#251`), or lost remote repositories/pushes (`EpicGames/lore#290`).
- Actionable verification error messages distinguishing post-migration native Lore branch advancement from unexpected Git divergence.
- Linux `.tar.gz` extraction fix in `fetch-lore` (`PurePosixPath(item.name).name`).

### Known limitations
- macOS support is deferred and untested in `0.1.0a1`.
- Symbolic links (`120000`, upstream `EpicGames/lore#291`), submodules (`160000`), octopus merges (3+ parents), multiple independent root commits, non-UTF-8 paths/metadata, Windows-reserved filenames, and Unicode normalization-only renames are explicitly refused.
- Remote migration is experimental; external production servers, public WebPKI CAs, and client-certificate mTLS are not validated/supported on Lore `0.16.0`.
