"""Recover persisted progress and exclude concurrent writers for an output."""

import json
import os
import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from .lfs import provenance
from .lore_cli import LORE_BUILD, cli_events, event_data, require_cli_version
from .preflight import PreflightError
from .verify import ZERO_HASH, discover_revisions, verify_committed_revisions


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


def saved_plan(plan, all_branches, pointers):
    return {
        "format": 1, "lore_build": LORE_BUILD, "all_branches": all_branches, "tip": plan.tip,
        "branches": plan.branches, "commits": list(plan.parents), "lfs": provenance(pointers),
    }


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


def recover(source, destination, cli, plan):
    require_cli_version(cli)
    lore = destination / "lore"
    if not lore.exists():
        return None
    with TemporaryDirectory(prefix="git2lore-resume-") as temporary:
        repository = Path(temporary)
        shutil.copytree(lore / ".lore", repository / ".lore")
        status = cli_events(cli, repository, "repository", "status")
        (details,) = event_data(status, "repositoryStatusRevision")
        if any(details[key] != ZERO_HASH for key in ("revisionStaged", "revisionMerged", "revisionRemote")):
            raise PreflightError("Resume requires an offline Lore store without staged or merged workspace state")
        listed = event_data(cli_events(cli, repository, "branch", "list"), "branchListEntry")
        if any(entry.get("archived") or entry.get("location") != "local" for entry in listed):
            raise PreflightError("Resume found an archived or remote Lore branch")
        branches = {entry["name"]: entry for entry in listed}
        hashes, entries = discover_revisions(cli, repository, plan.parents, (entry["latest"] for entry in listed))
        check_branch_progress(plan, hashes, branches)
        report = {"errors": [], "revisions": []}
        verify_committed_revisions(report, cli, repository, source, plan, hashes, entries, branches)
        if report["errors"]:
            raise PreflightError(f"Persisted Lore revisions failed resume verification: {report['errors']}")
        return Progress(bytes.fromhex(details["repository"]), hashes, branches)
