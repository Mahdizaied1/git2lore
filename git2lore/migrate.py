"""Validate a source and write its linear history to a fresh offline repository."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .git_source import inspect_commits, inspect_source, read_metadata, read_snapshot
from .graph import branch_plan, graph_mapping, linear_plan
from .lfs import lfs_storage_root, provenance, read_local_object, stage_local_object
from .preflight import PreflightError, read_git, resolve_tip
from .recovery import output_lock, recover, saved_plan, write_json
from .refs import excluded_refs, record_detached_heads, require_selected_branches

BUFFER_LIMIT = 8 * 1024 * 1024


def new_destination(source, destination, resume=False):
    if destination.is_symlink() or destination.is_junction() or (destination.exists() and not resume):
        raise PreflightError(f"Output already exists: {destination}")
    if resume and not destination.is_dir():
        raise PreflightError(f"Resume requires an existing migration directory: {destination}")
    destination = destination.resolve()
    if not destination.parent.is_dir():
        raise PreflightError(f"Output parent directory does not exist: {destination.parent}")

    private_paths = read_git(source, "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir")
    worktrees = read_git(source, "worktree", "list", "--porcelain", "-z")
    roots = [source.resolve()]
    roots.extend(Path(os.fsdecode(path)).resolve() for path in private_paths.splitlines() if path)
    roots.extend(Path(os.fsdecode(row[9:])).resolve() for row in worktrees.split(b"\0") if row.startswith(b"worktree "))
    if any(destination.is_relative_to(root) or root.is_relative_to(destination) for root in roots):
        raise PreflightError("Output must be outside the source repository and its worktrees")
    return destination


def migration_mapping(plan, hashes, all_branches, pointers, excluded, signed):
    if all_branches:
        mapping = graph_mapping(plan, hashes)
    else:
        mapping = {
            "format": 1, "tip": plan.tip,
            "revisions": [{"git": commit, "lore": hashes[commit]} for commit in plan.parents],
        }
    if pointers:
        mapping["lfs"] = provenance(pointers)
    if excluded:
        mapping["excluded_refs"] = excluded
    if signed:
        mapping["excluded_signatures"] = signed
    return mapping


def migrate(source, selection, destination, all_branches=False, resume=False, cli=None, exclude=frozenset()):
    try:
        from lore import LoreError

        from .lore_writer import require_sdk_version, write_graph
    except ImportError as error:
        raise PreflightError("Migration requires the lore-vcs 0.16.0 Python SDK") from error

    source = source.resolve()
    destination = new_destination(source, destination, resume)
    if resume and cli is None:
        raise PreflightError("Resume requires --lore with the pinned standalone Lore CLI")
    if resume:
        for name in ("plan.json", "mapping.json", ".git2lore.lock", "lore", "lore/.lore"):
            path = destination / name
            if path.is_symlink() or path.is_junction():
                raise PreflightError(f"Refusing linked migration state: {path}")
    if resume and not (destination / "plan.json").is_file():
        raise PreflightError("Resume requires the original plan.json produced by migrate")
    lfs_root = lfs_storage_root(source)
    lfs_storage = (lfs_root / "objects").resolve()
    if destination.is_relative_to(lfs_root) or lfs_root.is_relative_to(destination):
        raise PreflightError("Output must be outside the source Git LFS cache")
    resolve_tip(source, selection)
    excluded = excluded_refs(source, exclude)
    require_selected_branches(source, all_branches)
    if all_branches:
        plan = branch_plan(source, selection)
        checked = inspect_commits(source, plan.parents, lfs_storage, exclude)
    else:
        tip, commits, checked = inspect_source(source, selection, lfs_storage, exclude)
        plan = linear_plan(tip, commits)
    record_detached_heads(source, plan.parents, excluded, exclude)
    require_sdk_version()
    pointers = checked.pointers
    signed = checked.signed

    if not resume:
        destination.mkdir()
    checkpoint = destination / "plan.json"
    manifest = destination / "mapping.json"
    with output_lock(destination):
        record = saved_plan(plan, all_branches, pointers, excluded, signed)
        progress = None
        if resume:
            if json.loads(checkpoint.read_text(encoding="utf-8")) != record:
                raise PreflightError("The selected Git history or migration mode differs from plan.json")
            progress = recover(source, destination, cli.resolve(), plan)
            if manifest.exists():
                if progress is None or progress.hashes.keys() != plan.parents.keys():
                    raise PreflightError("A completed mapping exists but the Lore store is incomplete")
                mapping = migration_mapping(plan, progress.hashes, all_branches, pointers, excluded, signed)
                if json.loads(manifest.read_text(encoding="utf-8")) != mapping:
                    raise PreflightError("Completed mapping.json differs from verified Lore history")
                if progress.branches.keys() != plan.branches.keys() | set(plan.owners.values()):
                    raise PreflightError("A completed mapping exists but some Lore branches are missing")
                return mapping
        else:
            write_json(checkpoint, record)
        try:
            with TemporaryDirectory(prefix="git2lore-payload-") as scratch:
                staging = Path(scratch) / "payload"

                def read_payload(blob):
                    return payload_for(source, blob.oid, checked, lfs_storage, staging)

                hashes = write_graph(destination / "lore", plan, lambda commit: read_snapshot(source, commit),
                                     lambda commit: read_metadata(source, commit, exclude), read_payload, progress,
                                     resume=resume)
            if len(set(hashes.values())) != len(plan.parents):
                raise RuntimeError("Lore writer did not produce one distinct revision per Git commit")
            mapping = migration_mapping(plan, hashes, all_branches, pointers, excluded, signed)
            write_json(manifest, mapping)
        except (LoreError, RuntimeError, OSError, PreflightError) as error:
            raise PreflightError(f"Migration failed. Incomplete output remains at {destination}\n{error}") from error
    return mapping


def payload_for(source, oid, checked, lfs_storage, staging):
    pointer = checked.pointers.get(oid)
    size = pointer.size if pointer else checked.sizes[oid]
    if size <= BUFFER_LIMIT:
        return read_local_object(lfs_storage, pointer) if pointer else read_git(source, "cat-file", "blob", oid)
    if pointer:
        stage_local_object(lfs_storage, pointer, staging)
    else:
        with staging.open("wb") as destination:
            read_git(source, "cat-file", "blob", oid, stdout=destination)
        if staging.stat().st_size != size:
            raise PreflightError(f"Git blob {oid} changed size after validation")
    return staging
