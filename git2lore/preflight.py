"""Check the graph and tree entries of one selected Git history."""

import os
import subprocess
from pathlib import Path
from typing import NamedTuple

from .process import command_timeout

# Lore reads bit 0 of a node's caller-defined mode as the executable bit.
FILE_MODES = {b"100644": 0o644, b"100755": 0o755}


class PreflightError(Exception):
    """The selected Git history could not be inspected or failed a check."""


class GitBlob(NamedTuple):
    oid: str
    mode: int


def read_git(source, *args, payload=None, missing_status=None, stdout=subprocess.PIPE):
    # Avoid repo overrides from the invoking shell and prohibit fetching missing objects.
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    environment.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    command = ["git", "--no-replace-objects", "-C", str(source), *args]
    operation = " ".join(args)
    try:
        stdin_kwargs = {"input": payload} if payload is not None else {"stdin": subprocess.DEVNULL}
        result = subprocess.run(
            command, stdout=stdout, stderr=subprocess.PIPE,
            env=environment, timeout=command_timeout.get(),
            **stdin_kwargs,
        )
    except FileNotFoundError as error:
        raise PreflightError("Git was not found on PATH") from error
    except subprocess.TimeoutExpired as error:
        raise PreflightError(f"Git {operation} timed out") from error
    except OSError as error:
        raise PreflightError(f"Could not run Git {operation}: {error}") from error
    if result.returncode == missing_status:
        return None
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise PreflightError(f"Git {operation} failed (exit {result.returncode}): {detail}")
    return result.stdout or b""


def linear_history(source, tip):
    listed = read_git(source, "rev-list", "--parents", "--topo-order", tip)
    history = []
    expected = tip
    for row in listed.decode("ascii").splitlines():
        commit, *parents = row.split()
        if len(parents) > 1:
            raise PreflightError(f"Merge commit {commit} has {len(parents)} parents. Select a linear Git history")
        if commit != expected:
            raise PreflightError(f"Commit {commit} does not continue the selected linear history")
        history.append(commit)
        expected = parents[0] if parents else None
    if expected is not None:
        raise PreflightError(f"Selected Git history is incomplete. Expected commit {expected}")
    return list(reversed(history))


def tree_entries(source, commit):
    entries = read_git(source, "ls-tree", "-r", "-t", "-z", commit)
    seen = set()
    for entry in entries.split(b"\0")[:-1]:
        attributes, path = entry.split(b"\t", 1)
        mode, kind, object_id = attributes.split()
        try:
            name = path.decode("utf-8")
        except UnicodeDecodeError as error:
            raise PreflightError(f"Commit {commit} contains a path outside UTF-8: {path!r}") from error
        if name in seen or any(part in {"", ".", ".."} for part in name.split("/")):
            raise PreflightError(f"Commit {commit} contains an unsafe or duplicate Git path: {name!r}")
        seen.add(name)
        if (mode, kind) == (b"040000", b"tree"):
            yield name, None
        elif kind == b"blob" and mode in FILE_MODES:
            yield name, GitBlob(object_id.decode("ascii"), FILE_MODES[mode])
        else:
            description = attributes.decode("ascii").rsplit(" ", 1)[0]
            raise PreflightError(f"Commit {commit} contains unsupported Git mode/type {description} at {name!r}")


def resolve_tip(source: Path, selection: str):
    """Resolve a complete repository's selection to a Git commit ID."""
    source = source.resolve()
    is_bare, is_shallow = read_git(
        source, "rev-parse", "--is-bare-repository", "--is-shallow-repository"
    ).splitlines()
    root_option = "--absolute-git-dir" if is_bare == b"true" else "--show-toplevel"
    root = Path(os.fsdecode(read_git(source, "rev-parse", root_option).rstrip(b"\r\n")))
    if root.resolve() != source:
        raise PreflightError(f"Specify the repository root as --source: {root}")
    if is_shallow == b"true":
        raise PreflightError("Shallow Git history is incomplete. Use a repository with full history")

    grafts = read_git(source, "rev-parse", "--path-format=absolute", "--git-path", "info/grafts")
    if Path(os.fsdecode(grafts.rstrip(b"\r\n"))).is_file():
        raise PreflightError("Git grafts can override commit parents. Use a repository without info/grafts")

    resolved = read_git(source, "rev-parse", "--verify", "--end-of-options", f"{selection}^{{commit}}")
    return resolved.decode("ascii").strip()


def format_preflight_issues(issues, suggested_flags):
    """Format single or multi-issue preflight reports while keeping single issues verbatim."""
    unique_issues = list(dict.fromkeys(issues))
    if len(unique_issues) == 1:
        return unique_issues[0]
    lines = [f"Preflight found {len(unique_issues)} issues:"]
    for index, message in enumerate(unique_issues, start=1):
        lines.append(f"  {index}. {message}")
    unique_flags = list(dict.fromkeys(suggested_flags))
    if unique_flags:
        lines.append(f"Suggested flags: {' '.join(unique_flags)}")
    if any(not any(flag in message for flag in ("--exclude-", "--all-branches")) for message in unique_issues):
        lines.append("Additional unsupported Git conditions above must be resolved before migration.")
    return "\n".join(lines)


def collect_preflight(source: Path, selection: str, all_branches: bool = False, exclude=frozenset(), include_remote=None):
    """Validate a Git selection in one pass, raising one consolidated PreflightError if anything fails."""
    from .git_source import inspect_commits, inspect_source
    from .graph import branch_plan, linear_plan, remote_tracking_branches
    from .lfs import lfs_objects
    from .refs import audit_refs, check_detached_heads, check_selected_branches

    if include_remote is not None and not all_branches:
        raise PreflightError("Pass --all-branches with --include-remote")

    source = source.resolve()
    tip = resolve_tip(source, selection)
    included_remote_refs = frozenset()
    if include_remote is not None:
        _, included_remote_refs = remote_tracking_branches(source, include_remote)

    issues = []
    suggested_flags = []
    excluded, ref_issues, ref_flags = audit_refs(source, exclude, included_remote_refs)
    issues.extend(ref_issues)
    suggested_flags.extend(ref_flags)

    branch_issue, branch_flag = check_selected_branches(source, all_branches)
    if branch_issue is not None:
        issues.append(branch_issue)
        suggested_flags.append(branch_flag)

    lfs_storage = lfs_objects(source)
    plan = None
    checked = None
    try:
        if all_branches:
            plan = branch_plan(source, selection, include_remote=include_remote)
            checked = inspect_commits(source, plan.parents, lfs_storage, exclude, issues=issues, suggested_flags=suggested_flags)
            commit_set = set(plan.parents)
        else:
            tip, commits, checked = inspect_source(source, selection, lfs_storage, exclude, issues=issues, suggested_flags=suggested_flags)
            plan = linear_plan(tip, commits)
            commit_set = set(commits)
        detached_issue, detached_flag = check_detached_heads(source, commit_set, excluded, exclude)
        if detached_issue is not None:
            issues.append(detached_issue)
            suggested_flags.append(detached_flag)
    except PreflightError as error:
        issues.append(str(error))

    if issues:
        raise PreflightError(format_preflight_issues(issues, suggested_flags))
    return plan, checked, excluded, lfs_storage


def preflight(source: Path, selection: str, all_branches: bool = False, exclude=frozenset(), include_remote=None):
    """Validate a Git selection and return its resolved tip and commit IDs."""
    from .lfs import provenance

    plan, checked, excluded, _ = collect_preflight(
        source, selection, all_branches=all_branches, exclude=exclude, include_remote=include_remote,
    )
    if all_branches:
        result = {"tip": plan.tip, "branches": plan.branches, "commits": list(plan.parents)}
        if plan.include_remote is not None:
            result["include_remote"] = plan.include_remote
    else:
        result = {"tip": plan.tip, "commits": list(plan.parents)}
    if checked.pointers:
        result["lfs"] = provenance(checked.pointers)
    if excluded:
        result["excluded_refs"] = excluded
    if checked.signed:
        result["excluded_signatures"] = checked.signed
    return result
