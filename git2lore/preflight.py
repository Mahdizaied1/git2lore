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


def preflight(source: Path, selection: str, all_branches: bool = False, exclude=frozenset()):
    """Validate a Git selection and return its resolved tip and commit IDs."""
    from .git_source import inspect_commits, inspect_source
    from .graph import branch_plan
    from .lfs import lfs_objects, provenance
    from .refs import excluded_refs, record_detached_heads, require_selected_branches

    source = source.resolve()
    tip = resolve_tip(source, selection)
    excluded = excluded_refs(source, exclude)
    require_selected_branches(source, all_branches)
    lfs_storage = lfs_objects(source)
    if all_branches:
        plan = branch_plan(source, selection)
        checked = inspect_commits(source, plan.parents, lfs_storage, exclude)
        result = {"tip": plan.tip, "branches": plan.branches, "commits": list(plan.parents)}
    else:
        tip, commits, checked = inspect_source(source, selection, lfs_storage, exclude)
        result = {"tip": tip, "commits": commits}
    record_detached_heads(source, set(result["commits"]), excluded, exclude)
    if checked.pointers:
        result["lfs"] = provenance(checked.pointers)
    if excluded:
        result["excluded_refs"] = excluded
    if checked.signed:
        result["excluded_signatures"] = checked.signed
    return result
