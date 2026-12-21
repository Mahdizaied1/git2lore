"""Recover persisted progress and exclude concurrent writers for an output."""

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .lfs import provenance
from .lore_cli import LORE_BUILD, lore_service_session, require_cli_version
from .preflight import PreflightError
from .remote import configured_remote_url, parse_remote_url
from .verify import (
    ZERO_HASH,
    copy_lore_store,
    discover_revisions,
    inspect_lore_state,
    verify_committed_revisions,
)


@dataclass(frozen=True)
class Progress:
    repository_id: bytes
    hashes: dict[str, str]
    branches: dict[str, dict]


@contextmanager
def output_lock(destination):
    """Use a process-owned lock that the OS releases on termination."""
    with (destination / ".git2lore.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise PreflightError(f"Could not lock migration output {destination}: {error}") from error
        yield


def write_json(path, data):
    staging = NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False)
    temporary = Path(staging.name)
    try:
        with staging:
            json.dump(data, staging, indent=2)
            staging.write("\n")
            staging.flush()
            os.fsync(staging.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def saved_plan(plan, all_branches, pointers, excluded, signed, remote_url=None, archive_excluded=False, include_remote=None):
    record = {
        "format": 1, "lore_build": LORE_BUILD, "all_branches": all_branches, "tip": plan.tip,
        "branches": plan.branches, "commits": list(plan.parents), "lfs": provenance(pointers),
    }
    if include_remote is not None:
        record["include_remote"] = include_remote
    if excluded:
        record["excluded_refs"] = excluded
    if signed:
        record["excluded_signatures"] = signed
    if remote_url is not None:
        record["remote_url"] = remote_url
    if archive_excluded:
        record["archive_excluded"] = True
    return record


def check_branch_progress(plan, hashes, branches):
    if list(plan.parents)[:len(hashes)] != [commit for commit in plan.parents if commit in hashes]:
        raise PreflightError("Persisted Lore revisions are not a prefix of the migration plan")
    owners = set(plan.owners.values())
    if "main" not in branches or branches.keys() - (owners | plan.branches.keys()):
        raise PreflightError("Persisted Lore branch names differ from the migration plan")

    first_parents = {}
    current = {}
    for commit, parents in plan.parents.items():
        name = plan.owners[commit]
        first_parents.setdefault(name, parents[0] if parents else None)
        if commit in hashes:
            current[name] = commit
    if current.keys() - branches.keys():
        raise PreflightError("A persisted Lore revision is missing its owning branch")
    for name, branch in branches.items():
        if name in owners:
            tip = current.get(name, first_parents[name])
        else:
            tip = plan.branches[name]
        expected = ZERO_HASH if tip is None else hashes.get(tip)
        if expected is None or branch["latest"] != expected:
            raise PreflightError(f"Persisted Lore branch {name!r} has a divergent tip")


def recover(source, destination, cli, plan, remote_url=None):
    require_cli_version(cli)
    lore = destination / "lore"
    # The process can stop after mkdir and before the native SDK creates any state.
    if not lore.exists() or (lore.is_dir() and not any(lore.iterdir())):
        return None
    if remote_url is not None:
        expected_server, _, _ = parse_remote_url(remote_url)
        actual_server = configured_remote_url(lore)
        if actual_server != expected_server:
            raise PreflightError(
                f"Persisted Lore store remote {actual_server!r} does not match requested server {expected_server!r}"
            )
    with TemporaryDirectory(prefix="git2lore-resume-") as temporary:
        repository = Path(temporary)
        copy_lore_store(lore, repository)
        try:
            with lore_service_session(cli, enabled=len(plan.parents) >= 8) as service_env:
                repo_id, branches = inspect_lore_state(cli, repository, fast_local=True, service_env=service_env)
                hashes, entries = discover_revisions(
                    cli, repository, plan.parents, (entry["latest"] for entry in branches.values()),
                    fast_local=True, service_env=service_env,
                )
                check_branch_progress(plan, hashes, branches)
                report = {"errors": [], "revisions": []}
                verify_committed_revisions(
                    report, cli, repository, source, plan, hashes, entries, branches,
                    fast_local=True, service_env=service_env,
                )
        except RuntimeError as error:
            raise PreflightError(
                f"Could not open or inspect the existing Lore store at {lore}. "
                "Do not edit files inside .lore/ manually; keep this directory for diagnosis "
                f"and start a fresh migration with a new --output directory.\n{error}"
            ) from error
        if report["errors"]:
            raise PreflightError(f"Persisted Lore revisions failed resume verification: {report['errors']}")
        return Progress(repo_id, hashes, branches)
