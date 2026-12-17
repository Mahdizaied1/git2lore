"""Validate a source and write its linear history to a fresh offline repository."""

import json
import os
from pathlib import Path

from .git_source import inspect_commits, inspect_source, read_metadata, read_snapshot
from .graph import branch_plan, graph_mapping, linear_plan
from .lfs import lfs_objects, provenance, read_local_object
from .preflight import PreflightError, read_git
from .recovery import output_lock, recover, saved_plan, write_json


def new_destination(source, destination, resume=False):
    if destination.is_symlink() or (destination.exists() and not resume):
        raise PreflightError(f"Output already exists: {destination}")
    if resume and not destination.is_dir():
        raise PreflightError(f"Resume requires an existing migration directory: {destination}")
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


def migration_mapping(plan, hashes, all_branches, pointers):
    if all_branches:
        mapping = graph_mapping(plan, hashes)
    else:
        mapping = {
            "format": 1, "tip": plan.tip,
            "revisions": [{"git": commit, "lore": hashes[commit]} for commit in plan.parents],
        }
    if pointers:
        mapping["lfs"] = provenance(pointers)
    return mapping


def migrate(source, selection, destination, all_branches=False, resume=False, cli=None):
    try:
        from lore import LoreError

        from .lore_writer import require_sdk_version, write_graph
    except ImportError as error:
        raise PreflightError("Migration requires the lore-vcs 0.16.0 Python SDK") from error

    source = source.resolve()
    destination = new_destination(source, destination, resume)
    if resume and cli is None:
        raise PreflightError("Resume requires --lore with the pinned standalone Lore CLI")
    if resume and not (destination / "plan.json").is_file():
        raise PreflightError("Resume requires the original plan.json produced by migrate")
    lfs_storage = lfs_objects(source)
    if destination.is_relative_to(lfs_storage):
        raise PreflightError("Output must be outside the source Git LFS cache")
    if all_branches:
        plan = branch_plan(source, selection)
        pointers = inspect_commits(source, plan.parents, lfs_storage)
    else:
        tip, commits, pointers = inspect_source(source, selection, lfs_storage)
        plan = linear_plan(tip, commits)
    require_sdk_version()

    def read_payload(oid):
        if oid in pointers:
            return read_local_object(lfs_storage, pointers[oid])
        return read_git(source, "cat-file", "blob", oid)

    if not resume:
        destination.mkdir()
    checkpoint = destination / "plan.json"
    manifest = destination / "mapping.json"
    with output_lock(destination):
        record = saved_plan(plan, all_branches, pointers)
        progress = None
        if resume:
            if json.loads(checkpoint.read_text(encoding="utf-8")) != record:
                raise PreflightError("The selected Git history or migration mode differs from plan.json")
            progress = recover(source, destination, cli.resolve(), plan)
            if manifest.exists():
                if progress is None or progress.hashes.keys() != plan.parents.keys():
                    raise PreflightError("A completed mapping exists but the Lore store is incomplete")
                mapping = migration_mapping(plan, progress.hashes, all_branches, pointers)
                if json.loads(manifest.read_text(encoding="utf-8")) != mapping:
                    raise PreflightError("Completed mapping.json differs from verified Lore history")
                if progress.branches.keys() != plan.branches.keys() | set(plan.owners.values()):
                    raise PreflightError("A completed mapping exists but some Lore branches are missing")
                return mapping
        else:
            write_json(checkpoint, record)
        try:
            hashes = write_graph(destination / "lore", plan, lambda commit: read_snapshot(source, commit),
                                 lambda commit: read_metadata(source, commit), read_payload, progress)
            if len(set(hashes.values())) != len(plan.parents):
                raise RuntimeError("Lore writer did not produce one distinct revision per Git commit")
            mapping = migration_mapping(plan, hashes, all_branches, pointers)
            write_json(manifest, mapping)
        except (LoreError, RuntimeError, OSError, PreflightError) as error:
            raise PreflightError(f"Migration failed. Incomplete output remains at {destination}\n{error}") from error
    return mapping
