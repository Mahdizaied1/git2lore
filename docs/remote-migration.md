# Remote Server Migration (Experimental)

Offline local migration is the recommended workflow for `0.1.0a1`. Remote server migration (`--remote-url`) is **experimental** because upstream `loreserver 0.16.0` has crash-durability limitations if terminated before its flush delay completes.

## Offline vs. remote durability

| Mode | Recommended? | Durability & verification notes |
| --- | --- | --- |
| **Offline local (`migrate` → `verify`)** | **Yes (primary)** | Writes 100% of historical revision bytes into a self-contained local Lore store. Unaffected by server flush delays or thin-clone missing history ([`EpicGames/lore#251`](https://github.com/EpicGames/lore/issues/251)). |
| **Remote server (`--remote-url`)** | **Experimental** | Writes and verifies the full graph locally before pushing, then verifies via a fresh remote clone. Upstream `loreserver 0.16.0` can lose acknowledged pushes or repositories if killed before `flush_delay_seconds` elapses ([`EpicGames/lore#290`](https://github.com/EpicGames/lore/issues/290), [`EpicGames/lore#289`](https://github.com/EpicGames/lore/issues/289)). Keep the verified local output as your durable copy. |

## How remote migration works

Pass `--remote-url <url>` (for example `grpcs://127.0.0.1:50051/my-repo`) and `--lore <lore-cli>` to `migrate`. It creates a fresh remote-bound Lore repository, writes and independently verifies the complete graph locally before any push, and publishes each branch without `--force`.

- **Supported URL schemes:** `lore`, `lores`, `grpc`, and `grpcs` (empirically supported by `lore 0.16.0+3224`).
- **Refused URLs:** embedded credentials, query/fragment components, and multi-segment paths are refused.
- **Overwrite protection:** existing remote repositories and divergent remote branches are refused without overwriting.

## Example workflow

```text
git2lore migrate --source <git-repo> --tip main --output <new-dir> --lore <lore-cli> \
  --remote-url grpcs://127.0.0.1:50051/my-repo --ca-cert ./ca.pem --access-token-file ./token.txt --progress
git2lore verify  --source <git-repo> --tip main --output <new-dir> --lore <lore-cli> \
  --remote-url grpcs://127.0.0.1:50051/my-repo --ca-cert ./ca.pem --access-token-file ./token.txt --progress
```

`verify --remote-url` creates a fresh independent clone from the server (never reading the writer's local `lore/` directory) and checks every revision, parent relationship, branch tip, path, byte, mode, metadata header, LFS payload, and optional sidecar.

Pass `--progress` to emit throttled stage updates to `stderr` while keeping `stdout` pure JSON (automatic on interactive TTYs), or `--quiet` to suppress them.

## Authentication, TLS & retries

Authentication and TLS settings are supplied without placing secret values on the command line or writing them into `plan.json` or `mapping.json`:

- **TLS trust bundle:** `--ca-cert <pem-file>` (or `SSL_CERT_FILE`) configures trusted CA certificates for `grpcs://` and `lores://` connections.
- **Tokens and rotation:** set `LORE_ACCESS_TOKEN` / `LORE_IDENTITY_TOKEN`, or pass `--access-token-file <path>` / `--identity-token-file <path>`. Sending tokens over plaintext `grpc://` or `lore://` to non-loopback hosts is refused. Active token values are redacted from error output. Token files are proactively re-read before each branch push and on auth errors (`errorCode` 16/17), retrying only when the file contents changed.
- **Transient retries:** `--remote-retries N` (default `3`) and `--remote-retry-delay SECONDS` (default `1.0`) apply bounded exponential backoff (capped at `10.0` s) to transient transport errors while never retrying permanent errors, TLS failures or destination conflicts. On push retry, `migrate` re-checks remote branch state to skip branches that landed before a disconnect.
- **Identity, mode and isolated OIDC login:** optional `--identity <name>` and `--auth-mode auto|grpc|oidc` (or `LORE_AUTH_MODE`). Credentials stored by `lore auth login` can be reused by both CLI and SDK; for headless/isolated runs without touching OS keyrings, set `LORE_AUTH_STORE=fallback` and `LORE_AUTH_PATH=<private-path>` (issued JWTs must include a `root_domains` claim matching the server host).
- **Client-certificate mTLS:** not supported by Lore `0.16.0` CLI/SDK (`verify_client_certs` is server-internal only).

## Resuming an interrupted remote migration

To resume an interrupted local write or interrupted branch push, rerun `migrate` with the same options plus `--resume`:

```text
git2lore migrate --source <git-repo> --tip main --output <existing-dir> --lore <lore-cli> \
  --remote-url grpcs://127.0.0.1:50051/my-repo --resume
```

Only remote branches that are empty or already at the exact target revision are skipped or updated. Divergent remote branches are refused without overwriting.

## Disposable local testing & validation scope

To download the pinned `loreserver 0.16.0` binary for disposable local testing, run:

```text
git2lore fetch-lore --server --output <new-path>
```

Non-loopback cross-OS `grpcs://` and `lores://` TLS+JWT migration and verification have been validated between Windows x64 and Ubuntu 24.04 x64 (WSL2) using synthetic certificates and tokens. External production servers and public WebPKI CAs remain untested.
