"""Validate a source and write its linear history to a fresh offline repository."""

import json
import os
from pathlib import Path

from .git_source import inspect_commits, inspect_source, read_metadata, read_snapshot
from .graph import branch_plan, graph_mapping
from .lfs import lfs_objects, provenance, read_local_object
from .preflight import PreflightError, read_git


def new_destination(source, destination):
    if destination.exists() or destination.is_symlink():
        raise PreflightError(f"Output already exists: {destination}")
    destination = destination.resolve()
    if not destination.parent.is_dir():
        raise PreflightError(f"Output parent directory does not exist: {destination.parent}")

    private_paths = read_git(source, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    worktrees = read_git(source, "worktree", "list", "--porcelain", "-z")
    roots = [source.resolve()]
    roots.extend(Path(os.fsdecode(path)).resolve() for path in private_paths.rstrip(b"\r\n").split(b"\n"))
    roots.extend(Path(os.fsdecode(row[9:])).resolve() for row in worktrees.split(b"\0") if row.startswith(b"worktree "))
    if any(destination.is_relative_to(root) for root in roots):
        raise PreflightError("Output must be outside the source repository and its worktrees")
    return destination


def migrate(source, selection, destination, all_branches=False):
    try:
        from lore import LoreError

        from .lore_writer import require_sdk_version, write_graph, write_revisions
    except ImportError as error:
        raise PreflightError("Migration requires the lore-vcs 0.16.0 Python SDK") from error

    source = source.resolve()
    destination = new_destination(source, destination)
    lfs_storage = lfs_objects(source)
    if destination.is_relative_to(lfs_storage):
        raise PreflightError("Output must be outside the source Git LFS cache")
    if all_branches:
        plan = branch_plan(source, selection)
        pointers = inspect_commits(source, plan.parents, lfs_storage)
    else:
        tip, commits, pointers = inspect_source(source, selection, lfs_storage)
    require_sdk_version()

    def read_payload(oid):
        if oid in pointers:
            return read_local_object(lfs_storage, pointers[oid])
        return read_git(source, "cat-file", "blob", oid)

    destination.mkdir()
    try:
        if all_branches:
            hashes = write_graph(destination / "lore", plan, lambda commit: read_snapshot(source, commit),
                                 lambda commit: read_metadata(source, commit), read_payload)
            mapping = graph_mapping(plan, hashes)
        else:
            revisions = ((read_snapshot(source, commit), read_metadata(source, commit)) for commit in commits)
            hashes = write_revisions(destination / "lore", revisions, read_payload=read_payload)
            if len(set(hashes)) != len(commits):
                raise RuntimeError("Lore writer did not produce one distinct revision per Git commit")
            mapping = {
                "format": 1,
                "tip": tip,
                "revisions": [{"git": git, "lore": lore} for git, lore in zip(commits, hashes, strict=True)],
            }
        if pointers:
            mapping["lfs"] = provenance(pointers)
        staging = destination / "mapping.json.tmp"
        staging.write_text(json.dumps(mapping, indent=2) + "\n", encoding="utf-8")
        staging.rename(destination / "mapping.json")
    except (LoreError, RuntimeError, OSError, PreflightError) as error:
        raise PreflightError(f"Migration failed. Incomplete output remains at {destination}\n{error}") from error
    return mapping
