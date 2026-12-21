"""Validate a source and write its linear or branched history to a fresh Lore repository."""

import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from .git_source import inspect_commits, inspect_source, read_snapshot
from .graph import branch_plan, graph_mapping, linear_plan
from .lfs import lfs_storage_root, provenance, read_local_object, stage_local_object
from .lore_cli import require_cli_version
from .preflight import PreflightError, read_git, resolve_tip
from .recovery import output_lock, recover, saved_plan, write_json
from .refs import excluded_refs, record_detached_heads, require_selected_branches
from .sidecar import ARCHIVE_DIR, archive_summary, verify_excluded_archive, write_excluded_archive

BUFFER_LIMIT = 8 * 1024 * 1024
PREFETCH_BATCH_BYTES = 16 * 1024 * 1024
PREFETCH_BATCH_OBJECTS = 256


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


def migration_mapping(plan, hashes, all_branches, pointers, excluded, signed,
                      remote_url=None, archive_info=None):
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
    if remote_url is not None:
        mapping["remote_url"] = remote_url
    if archive_info is not None:
        mapping["excluded_archive"] = archive_info
    return mapping


def _recovery_hint(source, selection, destination, all_branches, exclude, remote_url, archive_excluded=False):
    parts = ["git2lore migrate", f"--source {source}", f"--tip {selection}", f"--output {destination}", "--resume", "--lore <lore-cli>"]
    if all_branches:
        parts.append("--all-branches")
    for kind in sorted(exclude):
        parts.append(f"--exclude-{kind}")
    if archive_excluded:
        parts.append("--archive-excluded")
    if remote_url is not None:
        parts.append(f"--remote-url {remote_url}")
    return " ".join(parts)


def migrate(source, selection, destination, all_branches=False, resume=False, cli=None,
            exclude=frozenset(), remote_url=None, remote_auth=None, on_progress=None,
            remote_retries=3, remote_retry_delay=1.0, archive_excluded=False):
    from .remote import (
        expected_branch_tips,
        inspect_remote_branches,
        parse_remote_url,
        redact_secrets,
        require_fresh_remote,
        validate_remote_for_push,
        wait_for_remote_branches,
    )
    from .verify import copy_lore_store, verify_local_store

    try:
        from lore import LoreError

        from .lore_writer import require_sdk_version, write_graph
    except ImportError as error:
        raise PreflightError("Migration requires the lore-vcs 0.16.0 Python SDK") from error

    def report_retry(attempt, max_attempts, reason):
        if on_progress is not None:
            on_progress("retry", attempt, max_attempts, detail=f"attempt {attempt}/{max_attempts} ({reason})")

    source = source.resolve()
    destination = new_destination(source, destination, resume)
    server_url = normalized_remote = None
    if remote_url is not None:
        server_url, _, normalized_remote = parse_remote_url(remote_url)
        if cli is None:
            raise PreflightError("Remote migration requires --lore with the pinned standalone Lore CLI")
        require_cli_version(cli.resolve())
    if resume and cli is None:
        raise PreflightError("Resume requires --lore with the pinned standalone Lore CLI")
    if resume:
        for name in ("plan.json", "mapping.json", ".git2lore.lock", "lore", "lore/.lore", ARCHIVE_DIR):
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

    if on_progress is not None:
        on_progress(
            "preflight",
            len(plan.parents),
            len(plan.parents),
            detail=(
                f"{len(plan.parents)} commits, {len(plan.branches)} branches, "
                f"{len(pointers)} LFS objects, {len(excluded)} excluded refs, {len(signed)} excluded signatures"
            ),
        )

    if normalized_remote is not None and not resume:
        require_fresh_remote(
            cli.resolve(), normalized_remote, auth=remote_auth,
            retries=remote_retries, delay=remote_retry_delay, on_retry=report_retry,
        )

    if not resume:
        destination.mkdir()
    checkpoint = destination / "plan.json"
    manifest = destination / "mapping.json"
    expected_tips = expected_branch_tips(plan)
    with output_lock(destination):
        record = saved_plan(
            plan, all_branches, pointers, excluded, signed,
            remote_url=normalized_remote, archive_excluded=archive_excluded,
        )
        progress = None
        if resume:
            if json.loads(checkpoint.read_text(encoding="utf-8")) != record:
                raise PreflightError("The selected Git history or migration mode differs from plan.json")
            progress = recover(source, destination, cli.resolve(), plan, remote_url=normalized_remote)
            if progress is None and normalized_remote is not None:
                require_fresh_remote(
                    cli.resolve(), normalized_remote, auth=remote_auth,
                    retries=remote_retries, delay=remote_retry_delay, on_retry=report_retry,
                )
            if manifest.exists():
                if progress is None or progress.hashes.keys() != plan.parents.keys():
                    raise PreflightError("A completed mapping exists but the Lore store is incomplete")
                archive_info = archive_summary(destination) if archive_excluded else None
                mapping = migration_mapping(
                    plan, progress.hashes, all_branches, pointers, excluded, signed,
                    remote_url=normalized_remote, archive_info=archive_info,
                )
                if json.loads(manifest.read_text(encoding="utf-8")) != mapping:
                    raise PreflightError("Completed mapping.json differs from verified Lore history")
                if progress.branches.keys() != expected_tips.keys():
                    raise PreflightError("A completed mapping exists but some Lore branches are missing")
                if archive_info is not None:
                    archive_errors = verify_excluded_archive(source, destination, excluded, signed, archive_info)
                    if archive_errors:
                        raise PreflightError(f"Completed excluded archive failed verification: {archive_errors}")
                if normalized_remote is not None:
                    with TemporaryDirectory(prefix="git2lore-remote-check-") as temp_check:
                        copy_lore_store(destination / "lore", Path(temp_check))
                        remote_branches = inspect_remote_branches(
                            cli.resolve(), Path(temp_check), auth=remote_auth,
                            retries=remote_retries, delay=remote_retry_delay, on_retry=report_retry,
                        )
                        already = validate_remote_for_push(remote_branches, expected_tips, progress.hashes)
                        if already != expected_tips.keys():
                            raise PreflightError("Completed mapping exists but some remote Lore branches are incomplete")
                return mapping
        else:
            write_json(checkpoint, record)
        try:
            with TemporaryDirectory(prefix="git2lore-payload-") as scratch:
                staging = Path(scratch) / "payload"
                prefetched = {}

                def prepare_commit(previous, current, cached_oids):
                    prefetched.clear()
                    prefetched.update(prefetch_small_blobs(source, needed_blob_oids(previous, current, cached_oids), checked))

                def read_payload(blob):
                    cached = prefetched.pop(blob.oid, None)
                    if cached is not None:
                        return cached
                    return payload_for(source, blob.oid, checked, lfs_storage, staging)

                def verify_before_push(_hashes):
                    verify_local_store(source, destination / "lore", cli.resolve(), plan, excluded, exclude, on_progress=on_progress)

                def remote_publish_plan(hashes, active_auth=remote_auth):
                    with TemporaryDirectory(prefix="git2lore-remote-plan-") as temp_plan:
                        copy_lore_store(destination / "lore", Path(temp_plan))
                        remote_branches = inspect_remote_branches(
                            cli.resolve(), Path(temp_plan), auth=active_auth,
                            retries=remote_retries, delay=remote_retry_delay, on_retry=report_retry,
                        )
                        return validate_remote_for_push(remote_branches, expected_tips, hashes)

                hashes = write_graph(
                    destination / "lore", plan, lambda commit: read_snapshot(source, commit),
                    lambda commit: checked.metadata[commit], read_payload, progress,
                    resume=resume, remote_url=normalized_remote, server_url=server_url,
                    remote_auth=remote_auth,
                    prepare_commit=prepare_commit,
                    verify_before_push=verify_before_push if normalized_remote is not None else None,
                    remote_publish_plan=remote_publish_plan if normalized_remote is not None else None,
                    on_progress=on_progress,
                    remote_retries=remote_retries,
                    remote_retry_delay=remote_retry_delay,
                )
            if len(set(hashes.values())) != len(plan.parents):
                raise RuntimeError("Lore writer did not produce one distinct revision per Git commit")
            if normalized_remote is not None:
                with TemporaryDirectory(prefix="git2lore-remote-confirm-") as temp_confirm:
                    copy_lore_store(destination / "lore", Path(temp_confirm))
                    wait_for_remote_branches(
                        cli.resolve(), Path(temp_confirm), expected_tips, hashes, auth=remote_auth,
                        retries=remote_retries, delay=remote_retry_delay, on_retry=report_retry,
                    )
            archive_info = None
            if archive_excluded and (excluded or signed):
                archive_path = destination / ARCHIVE_DIR
                if archive_path.exists():
                    archive_info = archive_summary(destination)
                    archive_errors = verify_excluded_archive(source, destination, excluded, signed, archive_info)
                    if archive_errors:
                        raise PreflightError(f"Existing excluded archive failed verification: {archive_errors}")
                else:
                    archive_info = write_excluded_archive(source, destination, excluded, signed)
                if on_progress is not None and archive_info is not None:
                    on_progress("archive", 1, 1, detail="wrote lossless non-native excluded-archive/")
            mapping = migration_mapping(
                plan, hashes, all_branches, pointers, excluded, signed,
                remote_url=normalized_remote, archive_info=archive_info,
            )
            write_json(manifest, mapping)
        except (LoreError, RuntimeError, OSError, PreflightError) as error:
            detail = redact_secrets(str(error), remote_auth)
            hint = _recovery_hint(source, selection, destination, all_branches, exclude, normalized_remote, archive_excluded)
            raise PreflightError(
                f"Migration failed. Incomplete output remains at {destination}\n"
                f"{detail}\n"
                f"Recovery: inspect the error, then rerun '{hint}' or start with a fresh --output directory."
            ) from error
    return mapping


def prefetch_small_blobs(source, oids, checked):
    """Batch-read small non-LFS Git blobs for one commit to avoid per-blob subprocess overhead."""
    small = sorted(
        oid for oid in set(oids)
        if oid not in checked.pointers and 0 < checked.sizes[oid] <= BUFFER_LIMIT
    )
    if len(small) <= 1:
        return {}
    result = {}
    batch = []
    batch_bytes = 0
    for oid in small:
        size = checked.sizes[oid]
        if batch and (len(batch) >= PREFETCH_BATCH_OBJECTS or batch_bytes + size > PREFETCH_BATCH_BYTES):
            _read_blob_batch(source, batch, result)
            batch = []
            batch_bytes = 0
        batch.append((oid, size))
        batch_bytes += size
    if batch:
        _read_blob_batch(source, batch, result)
    return result


def _read_blob_batch(source, batch, destination):
    request = "".join(f"{oid}\n" for oid, _ in batch).encode("ascii")
    response = io.BytesIO(read_git(source, "cat-file", "--batch", payload=request))
    for oid, size in batch:
        header = f"{oid} blob {size}\n".encode("ascii")
        if response.readline() != header:
            raise PreflightError(f"Git blob {oid} is missing or unreadable")
        data = response.read(size)
        if len(data) != size or response.read(1) != b"\n":
            raise PreflightError(f"Git returned an incomplete blob {oid}")
        destination[oid] = data


def needed_blob_oids(previous, current, cached_oids):
    added = {path.as_posix().casefold(): path for path in current.keys() - previous.keys()}
    removed = {path.as_posix().casefold(): path for path in previous.keys() - current.keys()}
    renamed = {removed[key]: added[key] for key in added.keys() & removed.keys()}
    if renamed:
        remapped = {}
        mapped_prev = {}
        for path in sorted(previous):
            parent = remapped.get(path.parent, path.parent)
            target = renamed.get(path, parent / path.name)
            remapped[path] = target
            mapped_prev[target] = previous[path]
        previous = mapped_prev
    needed = set()
    for path, blob in current.items():
        if blob is None or blob.oid in cached_oids:
            continue
        if path not in previous or previous[path] != blob:
            needed.add(blob.oid)
    return needed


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
