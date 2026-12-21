# Security Policy

## Supported versions

| Version | Status |
| --- | --- |
| `0.1.0a1` | Alpha release candidate (local validation on Windows x64 and Ubuntu 24.04 x64) |

## Reporting a vulnerability

Please do **not** open a public issue containing exploit details, credentials, or private repository data.

Report security issues privately to the maintainer via GitHub Security Advisories at <https://github.com/Mahdizaied1/git2lore/security/advisories/new> (once the repository is published) or wait for the maintainer's published contact channel on the repository profile.

Please include:
- A concise description of the issue and potential impact.
- Minimal reproduction steps using disposable synthetic repositories.
- Affected `git2lore` version, OS, Python version, and Lore CLI/SDK version.

## Security design notes

- **Source immutability:** `git2lore` reads Git objects only and refuses output paths inside the source repository, its Git directories, worktrees, or LFS cache.
- **Linked-state refusal:** symlinks and junctions in migration output/state directories are refused during `--resume` and `verify`.
- **No network LFS fetches:** Git LFS payloads are resolved strictly from local storage after size and SHA-256 verification.
- **Credential handling:** tokens are read from environment variables or files (never argv), rejected over plaintext non-loopback connections, and redacted from error output and reports.
- **TLS validation:** certificate validation is never disabled; custom CAs are supplied explicitly via `--ca-cert` or `SSL_CERT_FILE`.
- **Pinned binary downloads:** `git2lore fetch-lore` verifies SHA-256 digests against pinned Lore `0.16.0` release assets before writing the output file.
- **Known upstream server caveat:** remote migration is marked **experimental** because `loreserver 0.16.0` has known crash-durability issues (`EpicGames/lore#290`, `#289`). Treat local offline verified output as the primary durable artifact until upstream resolves those server guarantees.
