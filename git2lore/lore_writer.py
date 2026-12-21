"""Write snapshots through the Lore revision-tree SDK."""

from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

from lore import Lore, native
from lore.types import LoreAddress, LoreMetadata, LoreRevisionIdentifier, LoreRevisionTree, LoreStorageRemoteConfig
from lore.types.args import (
    LoreBranchInfoArgs,
    LoreGlobalArgs,
    LoreRepositoryCreateArgs,
    LoreRevisionGraphBranchCreateArgs,
    LoreRevisionGraphBranchPushArgs,
    LoreRevisionGraphBranchPushOptions,
    LoreRevisionTreeAddArgs,
    LoreRevisionTreeAddEntry,
    LoreRevisionTreeCloseArgs,
    LoreRevisionTreeCommitArgs,
    LoreRevisionTreeCommitOptions,
    LoreRevisionTreeDeleteArgs,
    LoreRevisionTreeDeleteEntry,
    LoreRevisionTreeLoadArgs,
    LoreRevisionTreeMetadataSetArgs,
    LoreRevisionTreeMetadataSetEntry,
    LoreRevisionTreeModifyArgs,
    LoreRevisionTreeModifyEntry,
    LoreRevisionTreeMoveArgs,
    LoreRevisionTreeMoveEntry,
    LoreRevisionTreeResolvePathArgs,
    LoreStorageCloseArgs,
    LoreStorageFlushArgs,
    LoreStorageOpenArgs,
    LoreStoragePutArgs,
    LoreStoragePutFileArgs,
    LoreStoragePutFileItem,
    LoreStoragePutItem,
)
from lore.types.enums import LoreAuthMode, LoreEventTag, LoreNodeType

from .lore_cli import LORE_BUILD
from .remote import (
    DEFAULT_REMOTE_RETRIES,
    DEFAULT_REMOTE_RETRY_DELAY,
    expected_branch_tips,
    push_order,
    redact_secrets,
    retry_remote,
    sdk_tls_env,
)

SDK_VERSION = "0.16.0"
PUT_BATCH_OBJECTS = 256
PUT_BATCH_BYTES = 16 * 1024 * 1024


def require_sdk_version():
    observed = version("lore-vcs"), native.lore_version()
    if observed != (SDK_VERSION, LORE_BUILD):
        raise RuntimeError(f"Expected SDK {SDK_VERSION} and library build {LORE_BUILD}, got {observed}")


def one_event(operation, tag):
    events = operation.filter_by_type([tag]).collect()
    if len(events) != 1:
        raise RuntimeError(f"Expected one {tag.name} event, got {len(events)}")
    return events[0]


def sdk_auth_kwargs(auth):
    if auth is None:
        return {}
    kwargs = {}
    if auth.identity:
        kwargs["identity"] = auth.identity
    if auth.identity_token:
        kwargs["identity_token"] = auth.identity_token
    if auth.access_token:
        kwargs["access_token"] = auth.access_token
    if auth.auth_mode:
        kwargs["auth_mode"] = LoreAuthMode[auth.auth_mode.upper()]
    return kwargs


@contextmanager
def open_store(settings, repository, remote_url=None):
    options = {"repository_path": str(repository.path)}
    if remote_url is not None:
        options["remote_config"] = LoreStorageRemoteConfig(remote_url=remote_url)
        options["has_remote_config"] = True
    store = one_event(
        Lore.storage_open(settings, LoreStorageOpenArgs(**options)),
        LoreEventTag.STORAGE_OPENED,
    ).handle_id
    try:
        yield store
    finally:
        Lore.storage_close(settings, LoreStorageCloseArgs(handle=store)).wait()


def push_branch(settings, store, repository_id, branch_id):
    return one_event(
        Lore.revision_graph_branch_push(
            settings,
            LoreRevisionGraphBranchPushArgs(
                store=store,
                repository=repository_id,
                branch=branch_id,
                options=LoreRevisionGraphBranchPushOptions(force=False, fast_forward_merge=False),
            ),
        ),
        LoreEventTag.REVISION_GRAPH_BRANCH_PUSHED,
    )


@contextmanager
def load_tree(settings, store, repository, parent=b""):
    loaded = one_event(
        Lore.revision_tree_load(
            settings, LoreRevisionTreeLoadArgs(store=store, repository=repository.id, revision_hash=parent)
        ),
        LoreEventTag.REVISION_TREE_LOADED,
    )
    tree = LoreRevisionTree(loaded.handle_id)
    try:
        yield tree
    finally:
        Lore.revision_tree_close(settings, LoreRevisionTreeCloseArgs(handle=tree)).wait()


def resolve_node(settings, tree, path):
    return one_event(
        Lore.revision_tree_resolve_path(settings, LoreRevisionTreeResolvePathArgs(handle=tree, path=path)),
        LoreEventTag.REVISION_TREE_RESOLVE_PATH_COMPLETE,
    ).node_id


def store_blob(settings, store, repository_id, payload):
    if isinstance(payload, Path):
        size = payload.stat().st_size
        operation = Lore.storage_put_file(settings, LoreStoragePutFileArgs(
            handle=store, items=[LoreStoragePutFileItem(partition=repository_id, path=str(payload))],
        ))
    elif payload:
        size = len(payload)
        operation = Lore.storage_put(settings, LoreStoragePutArgs(
            handle=store, items=[LoreStoragePutItem(partition=repository_id, data=payload)],
        ))
    else:
        # Lore represents empty files with the zero hash and no stored fragment.
        return 0, LoreAddress()
    stored = one_event(operation, LoreEventTag.STORAGE_PUT_ITEM_COMPLETE)
    if not stored.stored_local:
        raise RuntimeError(f"Lore did not persist a blob locally: {stored.error.message}")
    return size, stored.address


def store_blobs_batch(settings, store, repository_id, items):
    """Upload multiple small in-memory blobs per storage_put call, preserving caller IDs."""
    results = {}
    batch = []
    batch_bytes = 0

    def flush():
        if not batch:
            return
        put_items = [
            LoreStoragePutItem(id=item_id, partition=repository_id, data=data)
            for item_id, _, data in batch
        ]
        events = Lore.storage_put(
            settings, LoreStoragePutArgs(handle=store, items=put_items)
        ).filter_by_type([LoreEventTag.STORAGE_PUT_ITEM_COMPLETE]).collect()
        if len(events) != len(batch):
            raise RuntimeError(f"Expected {len(batch)} STORAGE_PUT_ITEM_COMPLETE events, got {len(events)}")
        by_id = {event.id: event for event in events}
        for item_id, oid, data in batch:
            event = by_id.get(item_id)
            if event is None:
                raise RuntimeError(f"Lore storage_put omitted completion for item {item_id}")
            if not event.stored_local:
                raise RuntimeError(f"Lore did not persist a blob locally: {event.error.message}")
            results[oid] = (len(data), event.address)
        batch.clear()

    for index, (oid, data) in enumerate(items, start=1):
        size = len(data)
        if batch and (len(batch) >= PUT_BATCH_OBJECTS or batch_bytes + size > PUT_BATCH_BYTES):
            flush()
            batch_bytes = 0
        batch.append((index, oid, data))
        batch_bytes += size
    flush()
    return results


def file_mode(payload):
    return getattr(payload, "mode", 0o644)


def apply_case_renames(settings, tree, previous, current):
    added = {path.as_posix().casefold(): path for path in current.keys() - previous.keys()}
    removed = {path.as_posix().casefold(): path for path in previous.keys() - current.keys()}
    renamed = {removed[key]: added[key] for key in added.keys() & removed.keys()}
    if not renamed:
        return previous

    # Walk parents first so a child can be resolved at its parent's new spelling.
    remapped = {}
    snapshot = {}
    for path in sorted(previous):
        parent = remapped.get(path.parent, path.parent)
        existing = parent / path.name
        target = renamed.get(path, existing)
        if target != existing:
            parent_name = "" if parent == PurePosixPath(".") else parent.as_posix()
            move = LoreRevisionTreeMoveEntry(
                node_id=resolve_node(settings, tree, existing.as_posix()),
                destination_parent_id=resolve_node(settings, tree, parent_name),
                dst_name=target.name,
            )
            Lore.revision_tree_move(settings, LoreRevisionTreeMoveArgs(handle=tree, entries=[move])).wait()
        remapped[path] = target
        snapshot[target] = previous[path]
    return snapshot


def update_tree(settings, tree, store, repository_id, previous, current, read_payload, blob_cache=None):
    """Paths map to file payload identifiers, optionally carrying a mode, and None for directories."""
    previous = apply_case_renames(settings, tree, previous, current)
    shared = previous.keys() & current.keys()
    replaced = {path for path in shared if (previous[path] is None) != (current[path] is None)}
    removed = (previous.keys() - current.keys()) | replaced
    deletes = [
        LoreRevisionTreeDeleteEntry(node_id=resolve_node(settings, tree, path.as_posix()))
        for path in sorted(removed)
        if not removed.intersection(path.parents)
    ]
    if deletes:
        Lore.revision_tree_delete(settings, LoreRevisionTreeDeleteArgs(handle=tree, entries=deletes)).wait()

    added_or_replaced = sorted((current.keys() - previous.keys()) | replaced)
    modified = [
        path for path in sorted(shared - replaced)
        if previous[path] != current[path]
    ]

    # Pre-upload uncached small in-memory blobs in batches when blob caching is active.
    # Upload Path-backed (>8 MiB) payloads immediately because read_payload may reuse one staging file.
    if blob_cache is not None:
        to_upload = []
        seen_oids = set()
        for path in (*added_or_replaced, *modified):
            payload = current[path]
            if payload is None:
                continue
            oid = getattr(payload, "oid", None)
            if oid is None or oid in blob_cache or oid in seen_oids:
                continue
            seen_oids.add(oid)
            raw = read_payload(payload)
            if isinstance(raw, Path):
                blob_cache[oid] = store_blob(settings, store, repository_id, raw)
            elif not raw:
                blob_cache[oid] = (0, LoreAddress())
            else:
                to_upload.append((oid, raw))
        if len(to_upload) > 1:
            blob_cache.update(store_blobs_batch(settings, store, repository_id, to_upload))
        elif len(to_upload) == 1:
            oid, raw = to_upload[0]
            blob_cache[oid] = store_blob(settings, store, repository_id, raw)

    def store_or_reuse(payload):
        oid = getattr(payload, "oid", None)
        if blob_cache is not None and oid is not None and oid in blob_cache:
            return blob_cache[oid]
        size, address = store_blob(settings, store, repository_id, read_payload(payload))
        if blob_cache is not None and oid is not None:
            blob_cache[oid] = (size, address)
        return size, address

    by_depth = {}
    for path in added_or_replaced:
        by_depth.setdefault(len(path.parts), []).append(path)
    for depth in sorted(by_depth):
        parent_nodes = {}
        entries = []
        for path in by_depth[depth]:
            payload = current[path]
            parent = "" if path.parent == PurePosixPath(".") else path.parent.as_posix()
            if parent not in parent_nodes:
                parent_nodes[parent] = resolve_node(settings, tree, parent)
            parent_id = parent_nodes[parent]
            if payload is None:
                entries.append(LoreRevisionTreeAddEntry(
                    parent_node_id=parent_id, name=path.name, kind=LoreNodeType.DIRECTORY,
                ))
            else:
                size, address = store_or_reuse(payload)
                entries.append(LoreRevisionTreeAddEntry(
                    parent_node_id=parent_id, name=path.name, kind=LoreNodeType.FILE,
                    mode=file_mode(payload), size=size, address=address,
                ))
        for start in range(0, len(entries), 256):
            Lore.revision_tree_add(settings, LoreRevisionTreeAddArgs(handle=tree, entries=entries[start:start + 256])).wait()

    edits = []
    for path in modified:
        payload = current[path]
        size, address = store_or_reuse(payload)
        edits.append(LoreRevisionTreeModifyEntry(
            node_id=resolve_node(settings, tree, path.as_posix()), mode=file_mode(payload), size=size,
            address=address,
        ))
    if edits:
        for start in range(0, len(edits), 256):
            Lore.revision_tree_modify(settings, LoreRevisionTreeModifyArgs(handle=tree, entries=edits[start:start + 256])).wait()


def commit_tree(settings, tree, metadata, branch_id, second_parent=b""):
    entries = []
    if branch_id is not None:
        entries.append(LoreRevisionTreeMetadataSetEntry(key="branch", value=LoreMetadata.from_context(branch_id)))
    for key, value in metadata.items():
        typed = LoreMetadata.from_numeric(value) if isinstance(value, int) else LoreMetadata.from_string(value)
        entries.append(LoreRevisionTreeMetadataSetEntry(key=key, value=typed))
    Lore.revision_tree_metadata_set(
        settings, LoreRevisionTreeMetadataSetArgs(handle=tree, entries=entries)
    ).wait()
    committed = one_event(
        Lore.revision_tree_commit(settings, LoreRevisionTreeCommitArgs(
            handle=tree, options=LoreRevisionTreeCommitOptions(parent_other=second_parent),
        )),
        LoreEventTag.REVISION_TREE_COMMIT_COMPLETE,
    )
    if not any(committed.revision_hash):
        raise RuntimeError("Lore tree commit returned the zero hash")
    return committed.revision_hash.hex()


def write_revisions(repository, revisions, read_payload=bytes):
    """Write (snapshot, metadata) pairs into a new offline repository."""
    require_sdk_version()
    repository.mkdir()
    settings = LoreGlobalArgs(repository_path=str(repository), offline=True, no_gc=True)
    try:
        created, branch = create_repository(settings)
        hashes = []
        previous = {}
        with open_store(settings, created) as store, load_tree(settings, store, created) as tree:
            for snapshot, metadata in revisions:
                update_tree(settings, tree, store, created.id, previous, snapshot, read_payload)
                hashes.append(commit_tree(settings, tree, metadata, branch.id if not hashes else None))
                previous = snapshot
        return hashes
    finally:
        Lore.shutdown()


def create_repository(settings, repository_url="git2lore-fixture"):
    repository = one_event(
        Lore.repository_create(settings, LoreRepositoryCreateArgs(repository_url=repository_url)),
        LoreEventTag.REPOSITORY_CREATE,
    )
    branch = one_event(Lore.branch_info(settings, LoreBranchInfoArgs(branch="main")), LoreEventTag.BRANCH_INFO)
    return repository, branch


def create_branch(settings, store, repository, name, parent):
    return one_event(
        Lore.revision_graph_branch_create(settings, LoreRevisionGraphBranchCreateArgs(
            store=store, repository=repository.id, name=name, from_=LoreRevisionIdentifier(hash=parent),
        )), LoreEventTag.REVISION_GRAPH_BRANCH,
    )


def flush_store(settings, store):
    Lore.storage_flush(settings, LoreStorageFlushArgs(handle=store)).wait()


def write_graph(repository, plan, snapshot, metadata, read_payload, progress=None, *,
                resume=False, remote_url=None, server_url=None, remote_auth=None,
                prepare_commit=None, verify_before_push=None, remote_publish_plan=None,
                on_progress=None, remote_retries=DEFAULT_REMOTE_RETRIES,
                remote_retry_delay=DEFAULT_REMOTE_RETRY_DELAY):
    """Commit each Git snapshot against its exact first and optional second parent."""
    settings = LoreGlobalArgs(repository_path=str(repository), offline=True, no_gc=True, sync_data=True)
    total = len(plan.parents)
    active_auth = remote_auth

    def report_retry(attempt, max_attempts, reason):
        if on_progress is not None:
            on_progress("retry", attempt, max_attempts, detail=f"attempt {attempt}/{max_attempts} ({reason})")

    try:
        if progress is None:
            try:
                repository.mkdir()
            except FileExistsError:
                if (not resume or repository.is_symlink() or repository.is_junction()
                        or not repository.is_dir() or any(repository.iterdir())):
                    raise
            if remote_url is not None:
                with sdk_tls_env(active_auth):
                    try:
                        def _create_remote(cur_auth):
                            nonlocal active_auth
                            active_auth = cur_auth
                            remote_settings = LoreGlobalArgs(
                                repository_path=str(repository), offline=False, no_gc=True, sync_data=True,
                                **sdk_auth_kwargs(cur_auth),
                            )
                            return create_repository(remote_settings, repository_url=remote_url)

                        created, main = retry_remote(
                            _create_remote,
                            auth=active_auth, retries=remote_retries, delay=remote_retry_delay, on_retry=report_retry,
                        )
                    except Exception as error:
                        if active_auth is not None and active_auth.has_tokens:
                            raise RuntimeError(redact_secrets(str(error), active_auth)) from None
                        raise
            else:
                created, main = create_repository(settings)
            branch_ids = {"main": main.id}
            branch_tips = {"main": None}
            hashes = {}
        else:
            created = SimpleNamespace(id=progress.repository_id, path=str(repository))
            hashes = dict(progress.hashes)
            source_ids = {revision: commit for commit, revision in hashes.items()}
            branch_ids = {name: bytes.fromhex(branch["id"]) for name, branch in progress.branches.items()}
            branch_tips = {name: source_ids.get(branch["latest"]) for name, branch in progress.branches.items()}
        last_commit, last_snapshot = None, {}
        uploaded_blobs = {}
        done = len(hashes)
        with open_store(settings, created) as store:
            for commit, parents in plan.parents.items():
                if commit in hashes:
                    continue
                name = plan.owners[commit]
                parent = parents[0] if parents else None
                first = bytes.fromhex(hashes[parent]) if parent else b""
                second = bytes.fromhex(hashes[parents[1]]) if len(parents) == 2 else b""
                if name not in branch_ids:
                    branch_ids[name] = create_branch(settings, store, created, name, first).branch
                    branch_tips[name] = parent
                if branch_tips[name] != parent:
                    raise RuntimeError(f"Lore branch {name!r} does not continue at Git parent {parent}")
                if parent == last_commit:
                    previous = last_snapshot
                else:
                    previous = snapshot(parent) if parent else {}
                current = snapshot(commit)
                if prepare_commit is not None:
                    prepare_commit(previous, current, uploaded_blobs)
                with load_tree(settings, store, created, first) as tree:
                    update_tree(settings, tree, store, created.id, previous, current, read_payload, uploaded_blobs)
                    hashes[commit] = commit_tree(settings, tree, metadata(commit), branch_ids[name], second)
                branch_tips[name] = commit
                last_commit, last_snapshot = commit, current
                flush_store(settings, store)
                done += 1
                if on_progress is not None:
                    on_progress("migrate", done, total)
            for name, tip in plan.branches.items():
                if name not in branch_ids:
                    alias = create_branch(settings, store, created, name, bytes.fromhex(hashes[tip]))
                    if alias.latest.hex() != hashes[tip]:
                        raise RuntimeError(f"Lore branch {name!r} did not retain its Git tip {tip}")
                    branch_ids[name] = alias.branch
                    branch_tips[name] = tip
                elif branch_tips[name] != tip:
                    raise RuntimeError(f"Lore branch {name!r} did not retain its Git tip {tip}")
            flush_store(settings, store)

        if remote_url is not None:
            if verify_before_push is not None:
                if on_progress is not None:
                    on_progress("pre-push-verify", 0, total)
                verify_before_push(hashes)
            if active_auth is not None and active_auth.can_refresh:
                active_auth = active_auth.refreshed()
            already_pushed = remote_publish_plan(hashes, active_auth) if remote_publish_plan is not None else set()
            expected_tips = expected_branch_tips(plan)
            ordered_branches = push_order(plan)
            with sdk_tls_env(active_auth):
                try:
                    for index, name in enumerate(ordered_branches, start=1):
                        if active_auth is not None and active_auth.can_refresh:
                            active_auth = active_auth.refreshed()
                        if name not in already_pushed:
                            attempt_seen = 0

                            def _push_one(cur_auth, branch_name=name):
                                nonlocal active_auth, already_pushed, attempt_seen
                                active_auth = cur_auth
                                if attempt_seen > 0 and remote_publish_plan is not None:
                                    # Check if the branch landed right before a disconnect.
                                    refreshed_pushed = remote_publish_plan(hashes, cur_auth)
                                    already_pushed.update(refreshed_pushed)
                                    if branch_name in already_pushed:
                                        return
                                attempt_seen += 1
                                remote_settings = LoreGlobalArgs(
                                    repository_path=str(repository), offline=False, no_gc=True, sync_data=True,
                                    **sdk_auth_kwargs(cur_auth),
                                )
                                with open_store(remote_settings, created, remote_url=server_url) as store:
                                    pushed = push_branch(remote_settings, store, created.id, branch_ids[branch_name])
                                expected_hash = hashes[expected_tips[branch_name]]
                                if pushed.remote_latest.hex() != expected_hash:
                                    raise RuntimeError(
                                        f"Remote Lore branch {branch_name!r} ended at {pushed.remote_latest.hex()}, "
                                        f"expected {expected_hash}"
                                    )

                            retry_remote(
                                _push_one,
                                auth=active_auth, retries=remote_retries, delay=remote_retry_delay, on_retry=report_retry,
                            )
                            already_pushed.add(name)
                        if on_progress is not None:
                            on_progress("push", index, len(ordered_branches))
                except Exception as error:
                    if active_auth is not None and active_auth.has_tokens:
                        raise RuntimeError(redact_secrets(str(error), active_auth)) from None
                    raise
        return hashes
    finally:
        Lore.shutdown()
