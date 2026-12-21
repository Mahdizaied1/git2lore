"""Helpers for remote-bound Lore repositories and independent server verification."""

import time
import tomllib
from urllib.parse import urlsplit

from .lore_cli import cli_events, event_data
from .preflight import PreflightError

REMOTE_SCHEMES = frozenset({"grpc", "grpcs", "quic", "quics"})
ZERO_HASH = "0" * 64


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
            f"Remote Lore URL must name a single repository path segment (e.g. grpc://host:port/repo): {url!r}"
        )
    server_url = f"{scheme}://{parts.netloc}"
    return server_url, repo_name, f"{server_url}/{repo_name}"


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


def require_fresh_remote(cli, remote_url: str) -> None:
    server_url, repo_name, normalized = parse_remote_url(remote_url)
    events = cli_events(cli, None, "repository", "list", server_url, offline=False)
    for entry in event_data(events, "repositoryListEntry"):
        if entry.get("name") == repo_name:
            raise PreflightError(f"Remote Lore repository already exists: {normalized}")


def inspect_remote_branches(cli, repository) -> dict[str, dict]:
    events = cli_events(cli, repository, "--remote", "branch", "list", offline=False)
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


def wait_for_remote_branches(cli, repository, expected_tips, hashes, timeout=15.0, interval=0.25) -> None:
    """Confirm that loreserver's branch listing exposes every pushed branch and tip."""
    deadline = time.monotonic() + timeout
    while True:
        branches = inspect_remote_branches(cli, repository)
        already = validate_remote_for_push(branches, expected_tips, hashes)
        if already == expected_tips.keys():
            return
        if time.monotonic() >= deadline:
            missing = sorted(expected_tips.keys() - already)
            raise PreflightError(
                f"Remote Lore server did not publish all expected branch tips within {timeout:.0f}s: {missing}"
            )
        time.sleep(interval)
