"""Helpers for remote-bound Lore repositories, TLS/auth handling, retries, and verification."""

import os
import time
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .lore_cli import cli_events, event_data
from .preflight import PreflightError

REMOTE_SCHEMES = frozenset({"lore", "lores", "grpc", "grpcs"})
SECURE_SCHEMES = frozenset({"lores", "grpcs"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
AUTH_MODES = frozenset({"auto", "grpc", "oidc"})
ZERO_HASH = "0" * 64
DEFAULT_REMOTE_RETRIES = 3
DEFAULT_REMOTE_RETRY_DELAY = 1.0
MAX_RETRY_BACKOFF = 10.0

_TRANSIENT_MARKERS = (
    "disconnected from server",
    '"errorcode":28',
    '"errorcode": 28',
    "lore error 28",
    "connection refused",
    "connection reset",
    "broken pipe",
    "timed out",
    "temporarily unavailable",
    "eof while parsing",
    "transport error",
    "h2 protocol error",
)
_PERMANENT_MARKERS = (
    "already exists",
    "divergent tip",
    "unexpected branches",
    '"errorcode":41',
    '"errorcode": 41',
    "moved on",
    "certificate",
    "unknown issuer",
    "invalid peer",
)
_AUTH_MARKERS = (
    "not authenticated",
    "not authorized",
    '"errorcode":16',
    '"errorcode": 16',
    '"errorcode":17',
    '"errorcode": 17',
    "lore error 16",
    "lore error 17",
)


@dataclass(frozen=True)
class RemoteAuth:
    """In-memory authentication and TLS configuration for remote Lore operations."""

    access_token: str = ""
    identity_token: str = ""
    identity: str = ""
    auth_mode: str = "auto"
    ca_cert: Path | None = None
    access_token_file: Path | None = None
    identity_token_file: Path | None = None

    @property
    def has_tokens(self) -> bool:
        return bool(self.access_token or self.identity_token)

    @property
    def can_refresh(self) -> bool:
        return self.access_token_file is not None or self.identity_token_file is not None

    def refreshed(self) -> "RemoteAuth":
        """Re-read token files from disk to pick up rotated credentials."""
        if not self.can_refresh:
            return self
        access = (
            read_token_file(self.access_token_file, "access token")
            if self.access_token_file is not None
            else self.access_token
        )
        identity_tok = (
            read_token_file(self.identity_token_file, "identity token")
            if self.identity_token_file is not None
            else self.identity_token
        )
        return RemoteAuth(
            access_token=access,
            identity_token=identity_tok,
            identity=self.identity,
            auth_mode=self.auth_mode,
            ca_cert=self.ca_cert,
            access_token_file=self.access_token_file,
            identity_token_file=self.identity_token_file,
        )


def is_transient_remote_error(message: str) -> bool:
    low = (message or "").lower()
    if any(marker in low for marker in _PERMANENT_MARKERS):
        return False
    return any(marker in low for marker in _TRANSIENT_MARKERS)


def is_auth_error(message: str) -> bool:
    low = (message or "").lower()
    return any(marker in low for marker in _AUTH_MARKERS)


def retry_remote(
    operation,
    *,
    auth: RemoteAuth | None = None,
    retries: int = DEFAULT_REMOTE_RETRIES,
    delay: float = DEFAULT_REMOTE_RETRY_DELAY,
    on_retry=None,
):
    """Run a remote operation with bounded retries on transient transport errors or rotated token files."""
    current_auth = auth
    attempt = 0
    while True:
        try:
            return operation(current_auth)
        except Exception as error:
            if attempt >= retries:
                raise
            message = str(error)
            if is_auth_error(message) and current_auth is not None and current_auth.can_refresh:
                new_auth = current_auth.refreshed()
                if (new_auth.access_token, new_auth.identity_token) != (
                    current_auth.access_token, current_auth.identity_token
                ):
                    current_auth = new_auth
                    attempt += 1
                    if on_retry is not None:
                        on_retry(attempt, retries, "refreshed token")
                    continue
                raise
            if not is_transient_remote_error(message):
                raise
            attempt += 1
            backoff = min(MAX_RETRY_BACKOFF, delay * (2 ** (attempt - 1)))
            if on_retry is not None:
                on_retry(attempt, retries, f"transient error, waiting {backoff:.1f}s")
            time.sleep(backoff)
            if current_auth is not None and current_auth.can_refresh:
                try:
                    current_auth = current_auth.refreshed()
                except PreflightError:
                    pass


def parse_remote_url(url: str) -> tuple[str, str, str]:
    """Validate a Lore repository URL and return (server_url, repo_name, normalized_url)."""
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise PreflightError(f"Invalid remote Lore URL: {url!r}")
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in REMOTE_SCHEMES:
        supported = ", ".join(sorted(REMOTE_SCHEMES))
        raise PreflightError(f"Unsupported remote Lore URL scheme {parts.scheme!r}. Use one of: {supported}")
    if parts.username is not None or parts.password is not None:
        raise PreflightError("Remote Lore URLs must not contain embedded credentials")
    if not parts.hostname:
        raise PreflightError(f"Remote Lore URL is missing a hostname: {url!r}")
    if parts.query or parts.fragment:
        raise PreflightError("Remote Lore URLs must not include query parameters or fragments")
    try:
        _ = parts.port
    except ValueError as error:
        raise PreflightError(f"Remote Lore URL has an invalid port: {url!r}") from error
    repo_name = parts.path.strip("/")
    if not repo_name or "/" in repo_name or repo_name in {".", ".."}:
        raise PreflightError(
            f"Remote Lore URL must name a single repository path segment (e.g. grpcs://host:port/repo): {url!r}"
        )
    server_url = f"{scheme}://{parts.netloc}"
    return server_url, repo_name, f"{server_url}/{repo_name}"


def _validate_token_value(value: str, label: str) -> str:
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise PreflightError(f"Invalid {label}: contains control characters or newlines")
    return value


def read_token_file(path: Path, label: str) -> str:
    """Read a single-line token from a file without including its contents in errors."""
    candidate = Path(path)
    if not candidate.is_file():
        raise PreflightError(f"{label} file does not exist or is not a file: {candidate}")
    try:
        raw = candidate.read_text(encoding="utf-8")
    except OSError as error:
        raise PreflightError(f"Could not read {label} file {candidate}: {error}") from error
    token = raw.rstrip("\r\n")
    if not token:
        raise PreflightError(f"{label} file is empty: {candidate}")
    return _validate_token_value(token, label)


def resolve_remote_auth(
    remote_url: str | None,
    *,
    ca_cert=None,
    identity=None,
    auth_mode=None,
    access_token_file=None,
    identity_token_file=None,
) -> RemoteAuth | None:
    """Build validated TLS/auth settings from files and environment variables only."""
    supplied = any(value is not None for value in (ca_cert, identity, auth_mode, access_token_file, identity_token_file))
    if remote_url is None:
        if supplied:
            raise PreflightError("Remote TLS and authentication options require --remote-url")
        return None

    server_url, _, _ = parse_remote_url(remote_url)
    parts = urlsplit(server_url)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()

    resolved_ca = None
    if ca_cert is not None:
        candidate = Path(ca_cert)
        if not candidate.is_file():
            raise PreflightError(f"CA certificate file does not exist or is not a file: {candidate}")
        resolved_ca = candidate.resolve()

    resolved_access_file = Path(access_token_file).resolve() if access_token_file is not None else None
    resolved_identity_file = Path(identity_token_file).resolve() if identity_token_file is not None else None

    if resolved_access_file is not None:
        access_token = read_token_file(resolved_access_file, "access token")
    else:
        access_token = _validate_token_value(os.environ.get("LORE_ACCESS_TOKEN", ""), "LORE_ACCESS_TOKEN")

    if resolved_identity_file is not None:
        identity_token = read_token_file(resolved_identity_file, "identity token")
    else:
        identity_token = _validate_token_value(os.environ.get("LORE_IDENTITY_TOKEN", ""), "LORE_IDENTITY_TOKEN")

    raw_mode = auth_mode if auth_mode is not None else os.environ.get("LORE_AUTH_MODE", "auto")
    resolved_mode = (raw_mode or "auto").strip().lower()
    if resolved_mode not in AUTH_MODES:
        supported = ", ".join(sorted(AUTH_MODES))
        raise PreflightError(f"Unsupported auth mode {raw_mode!r}. Use one of: {supported}")

    resolved_identity = identity if identity is not None else ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in resolved_identity):
        raise PreflightError("Invalid --identity value: contains control characters")

    if (access_token or identity_token) and scheme not in SECURE_SCHEMES and host not in LOOPBACK_HOSTS:
        raise PreflightError(
            f"Refusing to send authentication tokens over plaintext {scheme}:// to non-loopback host {host!r}. "
            "Use grpcs:// or lores://"
        )

    return RemoteAuth(
        access_token=access_token,
        identity_token=identity_token,
        identity=resolved_identity,
        auth_mode=resolved_mode,
        ca_cert=resolved_ca,
        access_token_file=resolved_access_file,
        identity_token_file=resolved_identity_file,
    )


def redact_secrets(text: str, auth: RemoteAuth | None) -> str:
    """Replace any active token values in text before displaying or raising errors."""
    if not text or auth is None:
        return text
    cleaned = text
    for secret in (auth.access_token, auth.identity_token):
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def cli_auth_env(auth: RemoteAuth | None) -> dict[str, str]:
    """Return environment variable overrides for online Lore CLI invocations."""
    if auth is None:
        return {}
    overrides = {}
    if auth.access_token:
        overrides["LORE_ACCESS_TOKEN"] = auth.access_token
    if auth.identity_token:
        overrides["LORE_IDENTITY_TOKEN"] = auth.identity_token
    if auth.auth_mode and auth.auth_mode != "auto":
        overrides["LORE_AUTH_MODE"] = auth.auth_mode
    if auth.ca_cert is not None:
        overrides["SSL_CERT_FILE"] = str(auth.ca_cert)
    return overrides


def cli_auth_args(auth: RemoteAuth | None) -> tuple[str, ...]:
    """Return safe (non-secret) CLI flags for online Lore CLI invocations."""
    if auth is not None and auth.identity:
        return ("--identity", auth.identity)
    return ()


@contextmanager
def sdk_tls_env(auth: RemoteAuth | None):
    """Temporarily set SSL_CERT_FILE for native Lore SDK calls when --ca-cert is provided."""
    if auth is None or auth.ca_cert is None:
        yield
        return
    previous = os.environ.get("SSL_CERT_FILE")
    os.environ["SSL_CERT_FILE"] = str(auth.ca_cert)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("SSL_CERT_FILE", None)
        else:
            os.environ["SSL_CERT_FILE"] = previous


def expected_branch_tips(plan) -> dict[str, str]:
    tips = {}
    for commit in plan.parents:
        tips[plan.owners[commit]] = commit
    tips.update(plan.branches)
    return tips


def push_order(plan) -> list[str]:
    """Publish owning branches before alias branches that share their target commit."""
    ordered = []
    seen = set()
    for commit in plan.parents:
        name = plan.owners[commit]
        if name not in seen:
            ordered.append(name)
            seen.add(name)
    if "main" not in seen:
        ordered.insert(0, "main")
        seen.add("main")
    for name in sorted(plan.branches):
        if name not in seen:
            ordered.append(name)
            seen.add(name)
    return ordered


def configured_remote_url(lore_dir) -> str:
    config = tomllib.loads((lore_dir / ".lore" / "config.toml").read_text(encoding="utf-8"))
    return config.get("remote_url", "")


def require_fresh_remote(
    cli,
    remote_url: str,
    auth: RemoteAuth | None = None,
    *,
    retries: int = DEFAULT_REMOTE_RETRIES,
    delay: float = DEFAULT_REMOTE_RETRY_DELAY,
    on_retry=None,
) -> None:
    server_url, repo_name, normalized = parse_remote_url(remote_url)
    events = retry_remote(
        lambda cur: cli_events(cli, None, "repository", "list", server_url, offline=False, auth=cur),
        auth=auth, retries=retries, delay=delay, on_retry=on_retry,
    )
    for entry in event_data(events, "repositoryListEntry"):
        if entry.get("name") == repo_name:
            raise PreflightError(f"Remote Lore repository already exists: {normalized}")


def inspect_remote_branches(
    cli,
    repository,
    auth: RemoteAuth | None = None,
    *,
    retries: int = DEFAULT_REMOTE_RETRIES,
    delay: float = DEFAULT_REMOTE_RETRY_DELAY,
    on_retry=None,
) -> dict[str, dict]:
    events = retry_remote(
        lambda cur: cli_events(cli, repository, "--remote", "branch", "list", offline=False, auth=cur),
        auth=auth, retries=retries, delay=delay, on_retry=on_retry,
    )
    listed = event_data(events, "branchListEntry")
    if any(entry.get("archived") or entry.get("location") != "remote" for entry in listed):
        raise PreflightError("Remote Lore repository contains an archived or non-remote branch")
    return {entry["name"]: entry for entry in listed}


def validate_remote_for_push(remote_branches, expected_tips, hashes) -> set[str]:
    unexpected = sorted(remote_branches.keys() - expected_tips.keys())
    if unexpected:
        raise PreflightError(f"Remote Lore repository has unexpected branches: {unexpected}")
    already_pushed = set()
    for name, entry in remote_branches.items():
        latest = entry["latest"]
        expected_hash = hashes[expected_tips[name]]
        if latest == expected_hash:
            already_pushed.add(name)
        elif latest != ZERO_HASH:
            raise PreflightError(f"Remote Lore branch {name!r} has a divergent tip {latest}; refusing to overwrite")
    return already_pushed


def wait_for_remote_branches(
    cli,
    repository,
    expected_tips,
    hashes,
    timeout=15.0,
    interval=0.25,
    auth: RemoteAuth | None = None,
    *,
    retries: int = DEFAULT_REMOTE_RETRIES,
    delay: float = DEFAULT_REMOTE_RETRY_DELAY,
    on_retry=None,
) -> None:
    """Confirm that loreserver's branch listing exposes every pushed branch and tip."""
    deadline = time.monotonic() + timeout
    while True:
        branches = inspect_remote_branches(cli, repository, auth=auth, retries=retries, delay=delay, on_retry=on_retry)
        already = validate_remote_for_push(branches, expected_tips, hashes)
        if already == expected_tips.keys():
            return
        if time.monotonic() >= deadline:
            missing = sorted(expected_tips.keys() - already)
            raise PreflightError(
                f"Remote Lore server did not publish all expected branch tips within {timeout:.0f}s: {missing}"
            )
        time.sleep(interval)
