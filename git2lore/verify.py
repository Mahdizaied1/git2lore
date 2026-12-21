"""Compare committed Git state against independent Lore CLI readback."""

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, TemporaryFile

from .git_source import object_sizes
from .graph import branch_plan, graph_mapping, linear_plan
from .lfs import POINTER_LIMIT, parse_pointer, provenance
from .lore_cli import LORE_BUILD, cli_events, event_data, lore_service_session, require_cli_version
from .preflight import PreflightError, linear_history, read_git, resolve_tip, tree_entries
from .refs import excluded_refs, record_detached_heads, require_selected_branches
from .remote import (
    DEFAULT_REMOTE_RETRIES,
    DEFAULT_REMOTE_RETRY_DELAY,
    expected_branch_tips,
    inspect_remote_branches,
    parse_remote_url,
    redact_secrets,
    retry_remote,
)
from .sidecar import verify_excluded_archive

ZERO_HASH = "0" * 64
BLOB_BATCH_BYTES = 16 * 1024 * 1024
BLOB_BATCH_OBJECTS = 256
DETAILS_BATCH_SIZE = 128
TARGETS_THRESHOLD = 32
SERVICE_THRESHOLD = 8
HASH_CHUNK_BYTES = 256 * 1024


def copy_lore_store(lore_dir, target_dir):
    if lore_dir.is_symlink() or lore_dir.is_junction():
        raise PreflightError(f"Refusing linked migration state: {lore_dir}")
    store = lore_dir / ".lore"
    if store.is_symlink() or store.is_junction():
        raise PreflightError(f"Refusing linked migration state: {store}")
    if not store.is_dir():
        raise PreflightError(f"Incomplete or damaged Lore store at {lore_dir}; use a fresh destination")
    for root, dirs, files in os.walk(store, followlinks=False):
        root_path = Path(root)
        for name in (*dirs, *files):
            entry = root_path / name
            if entry.is_symlink() or entry.is_junction():
                raise PreflightError(f"Refusing linked Lore store entry: {entry}")
    shutil.copytree(store, target_dir / ".lore")


def inspect_lore_state(cli, repository, *, fast_local=False, service_env=None):
    status = cli_events(cli, repository, "repository", "status", fast_local=fast_local, service_env=service_env)
    (details,) = event_data(status, "repositoryStatusRevision")
    if any(details[key] != ZERO_HASH for key in ("revisionStaged", "revisionMerged", "revisionRemote")):
        raise PreflightError("Lore store contains staged, merged or remote workspace state")
    listed = event_data(
        cli_events(cli, repository, "branch", "list", fast_local=fast_local, service_env=service_env),
        "branchListEntry",
    )
    if any(entry.get("archived") or entry.get("location") != "local" for entry in listed):
        raise PreflightError("Lore store contains an archived or remote branch")
    return bytes.fromhex(details["repository"]), {entry["name"]: entry for entry in listed}


def _parse_git_details(commit, raw_bytes, message_bytes):
    header_block = raw_bytes.decode("utf-8").split("\n\n", 1)[0]
    parents = []
    headers = {}
    signed = False
    for line in header_block.split("\n"):
        key, _, value = line.partition(" ")
        if key == "parent":
            parents.append(value)
        elif key in {"author", "committer"}:
            headers[key] = value
        elif key in {"gpgsig", "gpgsig-sha256"}:
            signed = True
    author_raw = headers["author"]
    committer_raw = headers["committer"]
    author, _, _ = author_raw.rsplit(" ", 2)
    committer, seconds, _ = committer_raw.rsplit(" ", 2)
    message = message_bytes.decode("utf-8")
    return parents, {
        "message": message,
        "timestamp": int(seconds) * 1000,
        "created-by": author,
        "committed-by": committer,
        "git-commit": commit,
        "git-author": author_raw,
        "git-committer": committer_raw,
    }, signed


def git_details(source, commit):
    # Git's pretty printer provides a separate metadata path from the writer's header parser.
    raw = read_git(source, "show", "--no-patch", "--no-notes", "--encoding=UTF-8", "--format=raw", commit)
    message = read_git(
        source, "show", "--no-patch", "--no-notes", "--encoding=UTF-8", "--format=format:%B", commit
    )
    return _parse_git_details(commit, raw, message)


def batch_git_details(source, commits):
    """Batch-read commit metadata through Git's pretty printer (separate path from writer)."""
    commit_list = list(commits)
    details = {}
    for start in range(0, len(commit_list), DETAILS_BATCH_SIZE):
        batch = commit_list[start:start + DETAILS_BATCH_SIZE]
        raw_parts = read_git(
            source, "show", "--no-patch", "--no-notes", "--encoding=UTF-8", "-z", "--format=raw", *batch
        ).split(b"\0")
        body_parts = read_git(
            source, "show", "--no-patch", "--no-notes", "--encoding=UTF-8", "-z", "--format=format:%B", *batch
        ).split(b"\0")
        if len(raw_parts) != len(batch) or len(body_parts) != len(batch):
            for commit in batch:
                details[commit] = git_details(source, commit)
            continue
        for commit, raw_bytes, body_bytes in zip(batch, raw_parts, body_parts, strict=True):
            details[commit] = _parse_git_details(commit, raw_bytes, body_bytes)
    return details


def materialized_paths(repository):
    paths = {}
    for item in repository.iterdir():
        if item.name == ".lore":
            continue
        descendants = item.rglob("*") if item.is_dir() and not item.is_symlink() else ()
        paths[item.name] = path_kind(item)
        for path in descendants:
            paths[path.relative_to(repository).as_posix()] = path_kind(path)
    return paths


def path_kind(path):
    if path.is_symlink():
        return "link"
    return "tree" if path.is_dir() else "file"


def metadata_digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(encoded).digest()


def compact_metadata(records):
    return {record["key"]: metadata_digest(record["value"]) for record in records}, len(records)


def _run_cli(cli, repository, *command, offline=True, auth=None, fast_local=False,
             service_env=None, remote_retries=0, remote_retry_delay=1.0, on_retry=None):
    if offline or remote_retries <= 0:
        return cli_events(
            cli, repository, *command, offline=offline, auth=auth,
            fast_local=fast_local, service_env=service_env,
        )
    return retry_remote(
        lambda cur: cli_events(cli, repository, *command, offline=False, auth=cur),
        auth=auth, retries=remote_retries, delay=remote_retry_delay, on_retry=on_retry,
    )


def compare_metadata(report, cli, repository, source, commit, entry, branch, parents, number, signed,
                     observed=None, *, offline=True, remote=False, auth=None, fast_local=False,
                     cached_details=None, service_env=None, remote_retries=0, remote_retry_delay=1.0,
                     on_retry=None):
    git_parents, expected, is_signed = cached_details if cached_details is not None else git_details(source, commit)
    if is_signed:
        signed.append(commit)
    revision = entry["revision"]
    if (git_parents, entry["parent"]) != parents or entry["revisionNumber"] != number:
        report["errors"].append(f"Revision {number}: unexpected parent chain or revision number")
    if observed is None:
        cmd = ("--remote", "revision", "info", revision) if remote else ("revision", "info", revision)
        info = _run_cli(
            cli, repository, *cmd, offline=offline, auth=auth, fast_local=fast_local,
            service_env=service_env, remote_retries=remote_retries, remote_retry_delay=remote_retry_delay,
            on_retry=on_retry,
        )
        summaries = event_data(info, "revisionInfo")
        if len(summaries) != 1 or any(summaries[0].get(key) != entry[key] for key in entry):
            report["errors"].append(f"Revision {number}: Lore history and revision info disagree")
        observed = compact_metadata(event_data(info, "metadata"))
    actual, count = observed
    expected = {
        key: {"tagName": "numeric" if isinstance(value, int) else "string", "data": value}
        for key, value in expected.items()
    }
    expected["branch"] = {"tagName": "context", "data": branch}
    expected = {key: metadata_digest(value) for key, value in expected.items()}
    mismatched = sorted(key for key in (expected.keys() | actual.keys()) if actual.get(key) != expected.get(key))
    if mismatched or len(actual) != count:
        report["errors"].append(f"Revision {number}: metadata mismatch or duplicate keys {mismatched}")
    return mismatched


def lore_file_info(cli, repository, revision, paths, *, offline=True, auth=None, fast_local=False,
                   service_env=None, remote_retries=0, remote_retry_delay=1.0, on_retry=None):
    result = {}
    if not paths:
        return result
    # Use a targets file outside the repository for large snapshots to avoid multiple CLI calls.
    total_chars = sum(len(path) + 3 for path in paths)
    if len(paths) > TARGETS_THRESHOLD or total_chars >= 4096:
        with TemporaryDirectory(prefix="git2lore-targets-") as scratch:
            targets_file = Path(scratch) / "targets.txt"
            targets_file.write_text(
                "\n".join(str(repository / PurePosixPath(path)) for path in paths) + "\n",
                encoding="utf-8",
            )
            events = _run_cli(
                cli, repository, "file", "info", "--revision", revision, "--targets", str(targets_file),
                offline=offline, auth=auth, fast_local=fast_local, service_env=service_env,
                remote_retries=remote_retries, remote_retry_delay=remote_retry_delay, on_retry=on_retry,
            )
            result.update((event["path"], event) for event in event_data(events, "fileInfo"))
        return result

    pending, characters = [], 0
    for path in paths:
        pending.append(path)
        characters += len(path) + 3
        if characters >= 4096:
            events = _run_cli(
                cli, repository, "file", "info", "--revision", revision, "--", *pending,
                offline=offline, auth=auth, fast_local=fast_local, service_env=service_env,
                remote_retries=remote_retries, remote_retry_delay=remote_retry_delay, on_retry=on_retry,
            )
            result.update((event["path"], event) for event in event_data(events, "fileInfo"))
            pending, characters = [], 0
    if pending:
        events = _run_cli(
            cli, repository, "file", "info", "--revision", revision, "--", *pending,
            offline=offline, auth=auth, fast_local=fast_local, service_env=service_env,
            remote_retries=remote_retries, remote_retry_delay=remote_retry_delay, on_retry=on_retry,
        )
        result.update((event["path"], event) for event in event_data(events, "fileInfo"))
    return result


def digest_blob(stream, oid, size, pointers):
    if size < POINTER_LIMIT:
        data = stream.read(size)
        if len(data) != size:
            raise PreflightError(f"Git returned an incomplete blob {oid}")
        pointer = parse_pointer(data)
        if pointer is not None:
            pointers[oid] = pointer
            return bytes.fromhex(pointer.sha256), pointer.size
        return hashlib.sha256(data).digest(), size

    hasher = hashlib.sha256()
    remaining = size
    while remaining:
        chunk = stream.read(min(HASH_CHUNK_BYTES, remaining))
        if not chunk:
            raise PreflightError(f"Git returned an incomplete blob {oid}")
        hasher.update(chunk)
        remaining -= len(chunk)
    return hasher.digest(), size


def source_digests(source, objects, pointers):
    if not objects:
        return
    if len(objects) == 1:
        oid, = objects
        with TemporaryFile() as blob:
            read_git(source, "cat-file", "blob", oid, stdout=blob)
            size = blob.seek(0, os.SEEK_END)
            blob.seek(0)
            yield oid, digest_blob(blob, oid, size, pointers)
        return

    # Bound temporary disk by the batch budget or one large blob, whichever is bigger.
    sizes = dict(object_sizes(source, objects))
    batch = []
    batch_bytes = 0
    for oid, size in sizes.items():
        if batch and (len(batch) >= BLOB_BATCH_OBJECTS or batch_bytes + size > BLOB_BATCH_BYTES):
            yield from digest_batch(source, batch, pointers)
            batch = []
            batch_bytes = 0
        batch.append((oid, size))
        batch_bytes += size
    if batch:
        yield from digest_batch(source, batch, pointers)


def digest_batch(source, batch, pointers):
    request = "".join(f"{oid}\n" for oid, _ in batch).encode("ascii")
    with TemporaryFile() as blob:
        read_git(source, "cat-file", "--batch", payload=request, stdout=blob)
        blob.seek(0)
        for oid, size in batch:
            header = f"{oid} blob {size}\n".encode("ascii")
            if blob.read(len(header)) != header:
                raise PreflightError(f"Git blob {oid} is missing or unreadable")
            digest = digest_blob(blob, oid, size, pointers)
            if blob.read(1) != b"\n":
                raise PreflightError(f"Git returned an incomplete blob {oid}")
            yield oid, digest


def compare_files(report, cli, repository, source, commit, revision, git_digests, pointers, number,
                  *, offline=True, auth=None, fast_local=False, service_env=None,
                  remote_retries=0, remote_retry_delay=1.0, on_retry=None):
    sync = _run_cli(
        cli, repository, "revision", "sync", revision,
        offline=offline, auth=auth, fast_local=fast_local, service_env=service_env,
        remote_retries=remote_retries, remote_retry_delay=remote_retry_delay, on_retry=on_retry,
    )
    targets = event_data(sync, "revisionSyncTarget")
    if len(targets) != 1 or targets[0].get("targetRevision") != revision:
        report["errors"].append(f"Revision {number}: sync did not select the requested revision")
    expected = dict(tree_entries(source, commit))
    seen = materialized_paths(repository)
    missing = sorted(expected.keys() - seen.keys())
    extra = sorted(seen.keys() - expected.keys())
    if missing or extra:
        report["errors"].append(f"Revision {number}: materialized paths differ")
    paths = sorted(path for path, blob in expected.items() if blob is not None and seen.get(path) == "file")
    info = lore_file_info(
        cli, repository, revision, paths,
        offline=offline, auth=auth, fast_local=fast_local, service_env=service_env,
        remote_retries=remote_retries, remote_retry_delay=remote_retry_delay, on_retry=on_retry,
    )
    required = {expected[path].oid for path in paths if info.get(path, {}).get("mode") == expected[path].mode}
    git_digests.update(source_digests(source, sorted(required - git_digests.keys()), pointers))
    mismatched = []
    for path, blob in expected.items():
        if path not in seen:
            continue
        if blob is None:
            if seen[path] != "tree":
                mismatched.append(path)
            continue
        if seen[path] != "file" or info.get(path, {}).get("mode") != blob.mode:
            mismatched.append(path)
            continue
        digest, size = git_digests[blob.oid]
        with (repository / PurePosixPath(path)).open("rb") as actual:
            status = os.fstat(actual.fileno())
            # Windows has no executable bit to materialize, so only the Lore record is comparable there.
            if os.name == "posix" and bool(status.st_mode & stat.S_IXUSR) != bool(blob.mode & 0o100):
                mismatched.append(path)
            elif status.st_size != size or hashlib.file_digest(actual, "sha256").digest() != digest:
                mismatched.append(path)
    if mismatched:
        report["errors"].append(f"Revision {number}: file bytes, kind or mode differ")
    return {"files_checked": len(paths), "missing_paths": missing, "extra_paths": extra, "mismatched_paths": sorted(mismatched)}


def compare_mapping(report, actual, expected, pointers, excluded, signed, exclude,
                    *, source=None, output=None, archive_excluded=False):
    if pointers:
        expected["lfs"] = provenance(pointers)
        report["lfs_objects_checked"] = len(pointers)
    if excluded:
        expected["excluded_refs"] = excluded
        report["excluded_refs"] = len(excluded)
    if signed:
        if "signatures" not in exclude:
            report["errors"].append(f"Git commit {signed[0]} is signed. Pass --exclude-signatures as for migrate")
        expected["excluded_signatures"] = signed
        report["excluded_signatures"] = len(signed)
    archive_info = actual.get("excluded_archive")
    if archive_info is not None:
        expected["excluded_archive"] = archive_info
    if actual != expected:
        report["errors"].append("Mapping differs from independently discovered history")
    if (archive_excluded or archive_info is not None) and (excluded or signed):
        if archive_info is None:
            report["errors"].append("Expected excluded_archive in mapping.json when --archive-excluded is set")
        else:
            archive_errors = verify_excluded_archive(source, output, excluded, signed, archive_info)
            if archive_errors:
                report["errors"].extend(archive_errors)
            else:
                report["excluded_archive_verified"] = True


def _manifest_branch_tips(manifest):
    if not isinstance(manifest, dict):
        return {}
    if "branches" in manifest and isinstance(manifest["branches"], dict):
        return {
            name: entry["lore"]
            for name, entry in manifest["branches"].items()
            if isinstance(entry, dict) and isinstance(entry.get("lore"), str)
        }
    revs = manifest.get("revisions")
    if isinstance(revs, list) and revs and isinstance(revs[-1], dict) and isinstance(revs[-1].get("lore"), str):
        return {"main": revs[-1]["lore"]}
    return {}


def discover_revisions(cli, repository, expected_commits, tips, *, offline=True, remote=False,
                       auth=None, fast_local=False, service_env=None, remote_retries=0,
                       remote_retry_delay=1.0, on_retry=None, branch_tips=None,
                       manifest_tips=None, target_label="Lore"):
    """Find the persisted Git identities by following native Lore parent hashes."""
    tip_to_branches = {}
    if branch_tips:
        for name, tip_hash in branch_tips.items():
            tip_to_branches.setdefault(tip_hash, []).append(name)
    pending = list(tips)
    by_hash = {}
    hashes = {}
    while pending:
        revision = pending.pop()
        if revision == ZERO_HASH or revision in by_hash:
            continue
        cmd = ("--remote", "revision", "info", revision) if remote else ("revision", "info", revision)
        info = _run_cli(
            cli, repository, *cmd, offline=offline, auth=auth, fast_local=fast_local,
            service_env=service_env, remote_retries=remote_retries, remote_retry_delay=remote_retry_delay,
            on_retry=on_retry,
        )
        (entry,) = event_data(info, "revisionInfo")
        records = event_data(info, "metadata")
        ids = [item["value"]["data"] for item in records if item["key"] == "git-commit"]
        if entry["revision"] != revision:
            raise ValueError(f"Unexpected or duplicate Git identity at Lore revision {revision}")
        if not ids:
            names = sorted(tip_to_branches.get(revision, ()))
            if names:
                branch_desc = ", ".join(repr(name) for name in names)
                expected_hash = (manifest_tips or {}).get(names[0])
                if expected_hash and expected_hash != revision:
                    raise ValueError(
                        f"{target_label} branch {branch_desc} has advanced past the migrated revision "
                        f"{expected_hash[:12]} (current tip {revision[:12]} is a native Lore revision "
                        "without git-commit metadata). Verify against the original migrated state before "
                        "continuing development on the destination, or confirm whether post-migration "
                        "Lore commits are expected."
                    )
                raise ValueError(
                    f"{target_label} branch {branch_desc} points to native Lore revision {revision[:12]} "
                    "without git-commit metadata. Confirm whether post-migration Lore commits were pushed "
                    "to the destination."
                )
            raise ValueError(
                f"{target_label} revision {revision} has no git-commit metadata "
                "(likely a native Lore revision added after migration)"
            )
        if len(ids) > 1:
            raise ValueError(f"Unexpected or duplicate Git identity at Lore revision {revision}")
        if ids[0] not in expected_commits:
            names = sorted(tip_to_branches.get(revision, ()))
            if names:
                branch_desc = ", ".join(repr(name) for name in names)
                raise ValueError(
                    f"{target_label} branch {branch_desc} diverged to unexpected Git commit {ids[0]} "
                    f"at Lore revision {revision[:12]}"
                )
            raise ValueError(f"Unexpected or duplicate Git identity at Lore revision {revision}")
        if ids[0] in hashes:
            raise ValueError(f"Unexpected or duplicate Git identity at Lore revision {revision}")
        hashes[ids[0]] = revision
        by_hash[revision] = entry, compact_metadata(records)
        pending.extend(entry["parent"])
    return hashes, by_hash


def verify_committed_revisions(report, cli, repository, source, plan, hashes, by_hash, branch_info,
                               *, offline=True, remote=False, auth=None, fast_local=False,
                               on_progress=None, stage="verify", service_env=None,
                               remote_retries=0, remote_retry_delay=1.0, on_retry=None):
    git_digests = {}
    pointers = {}
    signed = []
    numbers = {}
    commits_to_check = [commit for commit in plan.parents if commit in hashes]
    details_map = batch_git_details(source, commits_to_check) if commits_to_check else {}
    total = len(commits_to_check)
    done = 0
    for commit, parents in plan.parents.items():
        if commit not in hashes:
            continue
        revision = hashes[commit]
        entry, observed = by_hash[revision]
        number = max((numbers[parent] for parent in parents), default=0) + 1
        numbers[commit] = number
        lore_parents = [hashes[parent] for parent in parents] + [ZERO_HASH] * (2 - len(parents))
        metadata = compare_metadata(
            report, cli, repository, source, commit, entry, branch_info[plan.owners[commit]]["id"],
            (list(parents), lore_parents), number, signed, observed,
            offline=offline, remote=remote, auth=auth, fast_local=fast_local,
            cached_details=details_map.get(commit), service_env=service_env,
            remote_retries=remote_retries, remote_retry_delay=remote_retry_delay, on_retry=on_retry,
        )
        files = compare_files(
            report, cli, repository, source, commit, revision, git_digests, pointers, number,
            offline=offline, auth=auth, fast_local=fast_local, service_env=service_env,
            remote_retries=remote_retries, remote_retry_delay=remote_retry_delay, on_retry=on_retry,
        )
        report["revisions"].append({"git": commit, "lore": revision, "metadata_mismatches": metadata, **files})
        done += 1
        if on_progress is not None:
            on_progress(stage, done, total)
    return pointers, signed


def verify_local_store(source, lore_dir, cli, plan, excluded, exclude, on_progress=None):
    """Independently verify a closed local Lore store copy against the planned Git graph."""
    report = {"status": "fail", "tip": plan.tip, "lore_cli_build": LORE_BUILD, "errors": [], "revisions": []}
    with TemporaryDirectory(prefix="git2lore-verify-local-") as temporary:
        repository = Path(temporary)
        copy_lore_store(lore_dir, repository)
        with lore_service_session(cli, enabled=len(plan.parents) >= SERVICE_THRESHOLD) as service_env:
            _, branch_info = inspect_lore_state(cli, repository, fast_local=True, service_env=service_env)
            expected_tips = expected_branch_tips(plan)
            if branch_info.keys() != expected_tips.keys():
                raise PreflightError("Lore branch names differ from the planned Git branches and internal lines")
            try:
                hashes, by_hash = discover_revisions(
                    cli, repository, plan.parents, (entry["latest"] for entry in branch_info.values()),
                    fast_local=True, service_env=service_env,
                )
            except ValueError as error:
                raise PreflightError(str(error)) from error
            if hashes.keys() != plan.parents.keys():
                raise PreflightError("Lore branches do not reach the complete selected Git graph")
            if any(branch_info[name]["latest"] != hashes[tip] for name, tip in expected_tips.items()):
                raise PreflightError("A Lore branch tip differs from its expected Git commit")
            pointers, signed = verify_committed_revisions(
                report, cli, repository, source, plan, hashes, by_hash, branch_info,
                fast_local=True, on_progress=on_progress, stage="pre-push-verify", service_env=service_env,
            )
        if report["errors"]:
            raise PreflightError(f"Local Lore store failed pre-push verification: {report['errors']}")
        return hashes, pointers, signed


def verify_remote(source, selection, output, cli, remote_url, all_branches, excluded, exclude,
                  remote_auth=None, on_progress=None, remote_retries=DEFAULT_REMOTE_RETRIES,
                  remote_retry_delay=DEFAULT_REMOTE_RETRY_DELAY, archive_excluded=False, include_remote=None):
    _, _, normalized_remote = parse_remote_url(remote_url)
    included_remote_refs = frozenset()
    if all_branches:
        plan = branch_plan(source, selection, include_remote=include_remote)
        included_remote_refs = plan.included_remote_refs
    else:
        tip = resolve_tip(source, selection)
        plan = linear_plan(tip, linear_history(source, tip))
    excluded = excluded_refs(source, exclude, included_remote_refs)
    record_detached_heads(source, set(plan.parents), excluded, exclude)
    expected_tips = expected_branch_tips(plan)
    report = {
        "status": "fail", "tip": plan.tip, "remote_url": normalized_remote,
        "lore_cli_build": LORE_BUILD, "errors": [], "revisions": [],
    }
    manifest_path = output / "mapping.json"
    if manifest_path.is_symlink() or manifest_path.is_junction():
        raise PreflightError(f"Refusing linked migration state: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_tips = _manifest_branch_tips(manifest)

    def report_retry(attempt, max_attempts, reason):
        if on_progress is not None:
            on_progress("retry", attempt, max_attempts, detail=f"attempt {attempt}/{max_attempts} ({reason})")

    with TemporaryDirectory(prefix="git2lore-verify-remote-") as temporary:
        clone_dir = Path(temporary) / "clone"
        try:
            def _clone_once(cur_auth):
                if clone_dir.exists():
                    shutil.rmtree(clone_dir)
                cli_events(cli, None, "clone", "--cache", normalized_remote, str(clone_dir), offline=False, auth=cur_auth)
                return cur_auth

            active_auth = retry_remote(
                _clone_once, auth=remote_auth, retries=remote_retries, delay=remote_retry_delay, on_retry=report_retry,
            )
            branch_info = inspect_remote_branches(
                cli, clone_dir, auth=active_auth,
                retries=remote_retries, delay=remote_retry_delay, on_retry=report_retry,
            )
        except (PreflightError, RuntimeError) as error:
            report["errors"].append(redact_secrets(str(error), remote_auth))
            return report
        if branch_info.keys() != expected_tips.keys():
            report["errors"].append("Remote Lore branch names differ from the planned Git branches and internal lines")
            return report
        observed_tips = {name: entry["latest"] for name, entry in branch_info.items()}
        try:
            hashes, by_hash = discover_revisions(
                cli, clone_dir, plan.parents, observed_tips.values(),
                offline=False, remote=True, auth=active_auth,
                remote_retries=remote_retries, remote_retry_delay=remote_retry_delay, on_retry=report_retry,
                branch_tips=observed_tips, manifest_tips=manifest_tips, target_label="Remote Lore",
            )
            if hashes.keys() != plan.parents.keys():
                report["errors"].append("Remote Lore branches do not reach the complete selected Git graph")
                return report
            if any(branch_info[name]["latest"] != hashes[tip] for name, tip in expected_tips.items()):
                report["errors"].append("A remote Lore branch tip differs from its expected Git commit")
            pointers, signed = verify_committed_revisions(
                report, cli, clone_dir, source, plan, hashes, by_hash, branch_info,
                offline=False, remote=True, auth=active_auth, on_progress=on_progress,
                remote_retries=remote_retries, remote_retry_delay=remote_retry_delay, on_retry=report_retry,
            )
        except (PreflightError, ValueError, RuntimeError) as error:
            report["errors"].append(redact_secrets(str(error), active_auth))
            return report
        if all_branches:
            expected_mapping = graph_mapping(plan, hashes)
        else:
            expected_mapping = {
                "format": 1, "tip": plan.tip,
                "revisions": [{"git": git, "lore": hashes[git]} for git in plan.parents],
            }
        expected_mapping["remote_url"] = normalized_remote
        compare_mapping(
            report, manifest, expected_mapping, pointers, excluded, signed, exclude,
            source=source, output=output, archive_excluded=archive_excluded,
        )
    if not report["errors"]:
        report["status"] = "pass"
    return report


def verify_graph(source, selection, output, cli, excluded, exclude, on_progress=None,
                 archive_excluded=False, include_remote=None):
    plan = branch_plan(source, selection, include_remote=include_remote)
    excluded = excluded_refs(source, exclude, plan.included_remote_refs)
    record_detached_heads(source, plan.parents, excluded, exclude)
    report = {"status": "fail", "tip": plan.tip, "lore_cli_build": LORE_BUILD, "errors": [], "revisions": []}
    manifest_path = output / "mapping.json"
    if manifest_path.is_symlink() or manifest_path.is_junction():
        raise PreflightError(f"Refusing linked migration state: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_tips = _manifest_branch_tips(manifest)
    with TemporaryDirectory(prefix="git2lore-verify-graph-") as temporary:
        repository = Path(temporary)
        try:
            copy_lore_store(output / "lore", repository)
        except PreflightError as error:
            report["errors"].append(str(error))
            return report
        with lore_service_session(cli, enabled=len(plan.parents) >= SERVICE_THRESHOLD) as service_env:
            try:
                _, branch_info = inspect_lore_state(cli, repository, fast_local=True, service_env=service_env)
                expected_tips = expected_branch_tips(plan)
                if branch_info.keys() != expected_tips.keys():
                    report["errors"].append("Lore branch names differ from the planned Git branches and internal lines")
                    return report
                observed_tips = {name: entry["latest"] for name, entry in branch_info.items()}
                hashes, by_hash = discover_revisions(
                    cli, repository, plan.parents, observed_tips.values(),
                    fast_local=True, service_env=service_env,
                    branch_tips=observed_tips, manifest_tips=manifest_tips, target_label="Lore",
                )
                if hashes.keys() != plan.parents.keys():
                    report["errors"].append("Lore branches do not reach the complete selected Git graph")
                    return report
                if any(branch_info[name]["latest"] != hashes[tip] for name, tip in expected_tips.items()):
                    report["errors"].append("A Lore branch tip differs from its expected Git commit")
                pointers, signed = verify_committed_revisions(
                    report, cli, repository, source, plan, hashes, by_hash, branch_info,
                    fast_local=True, on_progress=on_progress, service_env=service_env,
                )
            except (PreflightError, RuntimeError, ValueError) as error:
                report["errors"].append(str(error))
                return report
            compare_mapping(
                report, manifest, graph_mapping(plan, hashes), pointers, excluded, signed, exclude,
                source=source, output=output, archive_excluded=archive_excluded,
            )
    if not report["errors"]:
        report["status"] = "pass"
    return report


def verify(source, selection, output, cli, all_branches=False, exclude=frozenset(),
           remote_url=None, remote_auth=None, on_progress=None,
           remote_retries=DEFAULT_REMOTE_RETRIES, remote_retry_delay=DEFAULT_REMOTE_RETRY_DELAY,
           archive_excluded=False, include_remote=None):
    from .graph import remote_tracking_branches

    if include_remote is not None and not all_branches:
        raise PreflightError("Pass --all-branches with --include-remote")
    require_cli_version(cli)
    tip = resolve_tip(source, selection)
    included_remote_refs = frozenset()
    if include_remote is not None:
        _, included_remote_refs = remote_tracking_branches(source, include_remote)
    excluded = excluded_refs(source, exclude, included_remote_refs)
    require_selected_branches(source, all_branches)
    if remote_url is not None:
        return verify_remote(
            source, selection, output, cli, remote_url, all_branches, excluded, exclude,
            remote_auth=remote_auth, on_progress=on_progress,
            remote_retries=remote_retries, remote_retry_delay=remote_retry_delay,
            archive_excluded=archive_excluded, include_remote=include_remote,
        )
    if all_branches:
        return verify_graph(
            source, selection, output, cli, excluded, exclude,
            on_progress=on_progress, archive_excluded=archive_excluded, include_remote=include_remote,
        )
    commits = linear_history(source, tip)
    record_detached_heads(source, set(commits), excluded, exclude)
    manifest_path = output / "mapping.json"
    if manifest_path.is_symlink() or manifest_path.is_junction():
        raise PreflightError(f"Refusing linked migration state: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_tips = _manifest_branch_tips(manifest)
    report = {"status": "fail", "tip": tip, "lore_cli_build": LORE_BUILD, "errors": [], "revisions": []}

    with TemporaryDirectory(prefix="git2lore-verify-") as temporary:
        repository = Path(temporary)
        try:
            copy_lore_store(output / "lore", repository)
        except PreflightError as error:
            report["errors"].append(str(error))
            return report
        with lore_service_session(cli, enabled=len(commits) >= SERVICE_THRESHOLD) as service_env:
            try:
                _, branches = inspect_lore_state(cli, repository, fast_local=True, service_env=service_env)
                if branches.keys() != {"main"}:
                    report["errors"].append("Lore branch names differ from the expected linear main branch")
                    return report
                (branch,) = event_data(
                    cli_events(cli, repository, "branch", "info", "main", fast_local=True, service_env=service_env),
                    "branchInfo",
                )
                history = cli_events(
                    cli, repository, "revision", "history", str(len(commits) + 1), "--branch", "main",
                    fast_local=True, service_env=service_env,
                )
                entries = event_data(history, "revisionHistoryEntry")[::-1]
                hashes = [entry["revision"] for entry in entries]
                if not hashes or branch["latest"] != hashes[-1] or len(hashes) != len(commits) or len(set(hashes)) != len(hashes):
                    expected_main = manifest_tips.get("main")
                    if len(hashes) > len(commits) and expected_main and hashes[len(commits) - 1] == expected_main:
                        report["errors"].append(
                            f"Lore branch 'main' has advanced {len(hashes) - len(commits)} revision(s) past the "
                            f"migrated revision {expected_main[:12]} (current tip {branch['latest'][:12]}). "
                            "Verify against the original migrated state before continuing development on the destination."
                        )
                    else:
                        report["errors"].append("Lore branch tip or history length differs from the selected Git history")
                    return report

                expected = {
                    "format": 1, "tip": tip,
                    "revisions": [{"git": git, "lore": lore} for git, lore in zip(commits, hashes, strict=True)],
                }
                details_map = batch_git_details(source, commits)
                git_digests = {}
                pointers = {}
                signed = []
                total = len(commits)
                for index, (commit, entry) in enumerate(zip(commits, entries, strict=True)):
                    number = index + 1
                    revision = entry["revision"]
                    parents = (commits[max(0, index - 1):index], [hashes[index - 1] if index else ZERO_HASH, ZERO_HASH])
                    metadata = compare_metadata(
                        report, cli, repository, source, commit, entry, branch["id"], parents, number, signed,
                        fast_local=True, cached_details=details_map.get(commit), service_env=service_env,
                    )
                    files = compare_files(
                        report, cli, repository, source, commit, revision, git_digests, pointers, number,
                        fast_local=True, service_env=service_env,
                    )
                    report["revisions"].append({"git": commit, "lore": revision, "metadata_mismatches": metadata, **files})
                    if on_progress is not None:
                        on_progress("verify", number, total)
            except (PreflightError, RuntimeError, ValueError) as error:
                report["errors"].append(str(error))
                return report
            compare_mapping(
                report, manifest, expected, pointers, excluded, signed, exclude,
                source=source, output=output, archive_excluded=archive_excluded,
            )

    if not report["errors"]:
        report["status"] = "pass"
    return report
