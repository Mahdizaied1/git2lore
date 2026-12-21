"""Read and validate committed Git snapshots before any Lore writes."""

import io
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .lfs import LfsPointer, POINTER_LIMIT, parse_pointer, verify_local_object
from .preflight import PreflightError, linear_history, read_git, resolve_tip, tree_entries

MAX_GIT_METADATA_BYTES = 512 * 1024
COMMIT_BATCH_SIZE = 256
BLOB_CHECK_BATCH_SIZE = 256
INVALID_PATH_CHARS = frozenset('<>:"\\|?*')
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    f"{prefix}{number}" for prefix in ("COM", "LPT") for number in "123456789¹²³"
}
IDENTITY = re.compile(r"(.+ <[^<>]*>) (\d+) ([+-][0-9]{4})", re.ASCII)
SIGNATURE_HEADERS = frozenset({"gpgsig", "gpgsig-sha256"})


@dataclass(frozen=True)
class CheckedBlobs:
    sizes: dict[str, int]
    pointers: dict[str, LfsPointer]
    signed: list[str] = field(default_factory=list)
    metadata: dict[str, dict] = field(default_factory=dict)


def read_snapshot(source, commit):
    return {PurePosixPath(name): oid for name, oid in tree_entries(source, commit)}


def read_metadata(source, commit, exclude=frozenset()):
    return parse_commit(source, commit, exclude)[0]


def parse_commit_bytes(commit, raw, exclude=frozenset(), *, allow_missing_signature_opt_in=False):
    """Parse raw Git commit bytes into Lore metadata and signature info."""
    if len(raw) > MAX_GIT_METADATA_BYTES or b"\0" in raw:
        raise PreflightError(f"Commit {commit} has oversized metadata or contains a NUL byte")
    try:
        headers, message = raw.decode("utf-8").split("\n\n", 1)
    except ValueError as error:
        raise PreflightError(f"Commit {commit} lacks UTF-8 metadata or a message separator") from error

    fields = {}
    key = None
    first_sig_key = None
    for header in headers.split("\n"):
        # Signature headers continue on lines that begin with a space.
        if header.startswith(" ") and key in SIGNATURE_HEADERS:
            continue
        key, _, value = header.partition(" ")
        if key == "parent":
            continue
        if key in SIGNATURE_HEADERS and key not in fields:
            if "signatures" not in exclude and not allow_missing_signature_opt_in:
                raise PreflightError(
                    f"Commit {commit} is signed ({key}), and Lore cannot carry Git signatures. "
                    "Pass --exclude-signatures to migrate without them and record the signed commits "
                    "in plan.json and mapping.json"
                )
            if first_sig_key is None:
                first_sig_key = key
            fields[key] = None
            continue
        if key not in {"tree", "author", "committer"} or key in fields:
            raise PreflightError(f"Commit {commit} contains an unsupported or duplicate Git header {key!r}")
        fields[key] = value

    author = IDENTITY.fullmatch(fields.get("author", ""))
    committer = IDENTITY.fullmatch(fields.get("committer", ""))
    if author is None or committer is None:
        raise PreflightError(f"Commit {commit} has an unsupported author or committer header")
    seconds = committer[2]
    if len(seconds) > 16 or not 0 < int(seconds) * 1000 < 2**63:
        raise PreflightError(f"Commit {commit} has a committer timestamp outside the supported range")

    metadata = {
        "message": message,
        "timestamp": int(seconds) * 1000,
        "created-by": author[1],
        "committed-by": committer[1],
        "git-commit": commit,
        "git-author": fields["author"],
        "git-committer": fields["committer"],
    }
    if allow_missing_signature_opt_in:
        return metadata, first_sig_key
    return metadata, first_sig_key is not None


def parse_commit(source, commit, exclude=frozenset()):
    """Return a commit's Lore metadata and whether an explicitly excluded signature was dropped."""
    raw = read_git(source, "cat-file", "commit", commit)
    return parse_commit_bytes(commit, raw, exclude)


def read_commits_batch(source, commits, exclude=frozenset(), *, allow_missing_signature_opt_in=False, issues=None):
    """Batch-read and validate commit objects via git cat-file --batch."""
    commit_list = list(commits)
    parsed = {}
    for start in range(0, len(commit_list), COMMIT_BATCH_SIZE):
        batch = commit_list[start:start + COMMIT_BATCH_SIZE]
        request = ("\n".join(batch) + "\n").encode("ascii")
        response = io.BytesIO(read_git(source, "cat-file", "--batch", payload=request))
        for commit in batch:
            line = response.readline()
            prefix = f"{commit} commit ".encode("ascii")
            if not line.startswith(prefix) or not line.endswith(b"\n"):
                raise PreflightError(f"Git commit {commit} is missing or unreadable")
            try:
                size = int(line[len(prefix):-1])
            except ValueError as error:
                raise PreflightError(f"Git commit {commit} has an invalid size header") from error
            if size > MAX_GIT_METADATA_BYTES:
                raise PreflightError(f"Commit {commit} has oversized metadata or contains a NUL byte")
            raw = response.read(size)
            if len(raw) != size or response.read(1) != b"\n":
                raise PreflightError(f"Git returned an incomplete commit {commit}")
            if issues is None:
                parsed[commit] = parse_commit_bytes(
                    commit, raw, exclude, allow_missing_signature_opt_in=allow_missing_signature_opt_in,
                )
            else:
                try:
                    parsed[commit] = parse_commit_bytes(
                        commit, raw, exclude, allow_missing_signature_opt_in=allow_missing_signature_opt_in,
                    )
                except PreflightError as error:
                    issues.append(str(error))
                    parsed[commit] = (None, None)
    return parsed


def portable_paths(snapshot, commit):
    paths = {}
    for path in snapshot:
        name = path.name
        key = unicodedata.normalize("NFC", path.as_posix()).casefold()
        if (len(name.encode("utf-8")) > 255 or name.endswith((".", " ")) or name.casefold() in {".git", ".lore"}
                or name.split(".", 1)[0].rstrip().upper() in RESERVED_NAMES
                or any(char in INVALID_PATH_CHARS or ord(char) < 32 or ord(char) == 127 for char in name)):
            raise PreflightError(f"Commit {commit} contains an unsupported path {path.as_posix()!r}")
        if key in paths and paths[key] != path:
            raise PreflightError(f"Commit {commit} contains colliding paths {paths[key]} and {path}")
        paths[key] = path
    return paths


def validate_transition(commit, previous_paths, paths):
    for key in previous_paths.keys() & paths.keys():
        previous, current = previous_paths[key], paths[key]
        if previous != current and previous.as_posix().casefold() != current.as_posix().casefold():
            raise PreflightError(f"Commit {commit} changes the Unicode normalization of {current}")


def object_sizes(source, objects):
    request = ("\n".join(objects) + "\n").encode("ascii")
    info = read_git(source, "cat-file", "--batch-check", payload=request).decode("ascii").splitlines()
    for oid, record in zip(objects, info, strict=True):
        parts = record.split()
        if len(parts) != 3 or parts[:2] != [oid, "blob"]:
            raise PreflightError(f"Git blob {oid} is missing or unreadable")
        yield oid, int(parts[2])


def validate_blob_batch(source, objects, lfs_storage):
    sizes = dict(object_sizes(source, objects))
    small = [(oid, size) for oid, size in sizes.items() if size < POINTER_LIMIT]
    if not small:
        return CheckedBlobs(sizes, {})
    request = ("\n".join(oid for oid, _ in small) + "\n").encode("ascii")
    response = io.BytesIO(read_git(source, "cat-file", "--batch", payload=request))
    pointers = {}
    for oid, size in small:
        header = f"{oid} blob {size}\n".encode("ascii")
        if response.readline() != header:
            raise PreflightError(f"Git blob {oid} is missing or unreadable")
        data = response.read(size)
        if len(data) != size or response.read(1) != b"\n":
            raise PreflightError(f"Git returned an incomplete blob {oid}")
        try:
            pointer = parse_pointer(data)
            if pointer is not None:
                verify_local_object(lfs_storage, pointer)
                pointers[oid] = pointer
        except PreflightError as error:
            raise PreflightError(f"Git blob {oid}: {error}") from error
    return CheckedBlobs(sizes, pointers)


def _flush_blob_checks(source, unchecked, checked, lfs_storage):
    objects = list(unchecked)
    for start in range(0, len(objects), BLOB_CHECK_BATCH_SIZE):
        batch = objects[start:start + BLOB_CHECK_BATCH_SIZE]
        try:
            validated = validate_blob_batch(source, batch, lfs_storage)
        except PreflightError as error:
            for oid in batch:
                if oid in str(error):
                    commit, path = unchecked[oid]
                    raise PreflightError(f"Commit {commit}, path {path}: {error}") from error
            first_commit, _ = unchecked[batch[0]]
            raise PreflightError(f"Could not validate blobs for commit {first_commit}: {error}") from error
        checked.sizes.update(validated.sizes)
        checked.pointers.update(validated.pointers)
    unchecked.clear()


def validate_blobs(source, commit, current, checked, lfs_storage):
    unchecked = {}
    for path, blob in current.items():
        if blob is not None and blob.oid not in checked.sizes:
            unchecked[blob.oid] = (commit, path)
    if unchecked:
        _flush_blob_checks(source, unchecked, checked, lfs_storage)


def inspect_commits(source, commits, lfs_storage, exclude=frozenset(), *, issues=None, suggested_flags=None):
    checked = CheckedBlobs({}, {})
    collect = issues is not None
    parsed = read_commits_batch(
        source, commits.keys(), exclude,
        allow_missing_signature_opt_in=collect,
        issues=issues,
    )
    first_signed = None
    first_sig_key = None
    previous_paths = {}
    previous_commit = None
    unchecked = {}
    for commit, parents in commits.items():
        parent = parents[0] if parents else None
        if parent != previous_commit:
            try:
                previous_paths = portable_paths(read_snapshot(source, parent), parent) if parent else {}
            except PreflightError as error:
                if not collect:
                    raise
                previous_paths = {}
                if len(issues) < 20:
                    issues.append(str(error))
        try:
            current = read_snapshot(source, commit)
            paths = portable_paths(current, commit)
            if previous_paths:
                validate_transition(commit, previous_paths, paths)
        except PreflightError as error:
            if not collect:
                raise
            current = {}
            paths = {}
            if len(issues) < 20:
                issues.append(str(error))
        metadata, sig_info = parsed[commit]
        if metadata is not None:
            checked.metadata[commit] = metadata
        if collect:
            if sig_info is not None:
                checked.signed.append(commit)
                if first_signed is None:
                    first_signed = commit
                    first_sig_key = sig_info
        elif sig_info:
            checked.signed.append(commit)
        for path, blob in current.items():
            if blob is not None and blob.oid not in checked.sizes and blob.oid not in unchecked:
                unchecked[blob.oid] = (commit, path)
                if len(unchecked) >= BLOB_CHECK_BATCH_SIZE:
                    if not collect:
                        _flush_blob_checks(source, unchecked, checked, lfs_storage)
                    else:
                        try:
                            _flush_blob_checks(source, unchecked, checked, lfs_storage)
                        except PreflightError as error:
                            unchecked.clear()
                            if len(issues) < 20:
                                issues.append(str(error))
        previous_paths = paths
        previous_commit = commit
    if unchecked:
        if not collect:
            _flush_blob_checks(source, unchecked, checked, lfs_storage)
        else:
            try:
                _flush_blob_checks(source, unchecked, checked, lfs_storage)
            except PreflightError as error:
                unchecked.clear()
                if len(issues) < 20:
                    issues.append(str(error))
    if collect and first_signed is not None and "signatures" not in exclude:
        count = len(checked.signed)
        noun = "commit is" if count == 1 else f"commits are"
        issues.append(
            f"Commit {first_signed} is signed ({first_sig_key}), and Lore cannot carry Git signatures"
            + (f" ({count} signed {noun} in the selected history)" if count > 1 else "")
            + ". Pass --exclude-signatures to migrate without them and record the signed commits "
            "in plan.json and mapping.json"
        )
        if suggested_flags is not None:
            suggested_flags.append("--exclude-signatures")
    return checked


def inspect_source(source, selection, lfs_storage, exclude=frozenset(), *, issues=None, suggested_flags=None):
    tip = resolve_tip(source, selection)
    commits = linear_history(source, tip)
    parents = {commit: commits[max(0, index - 1):index] for index, commit in enumerate(commits)}
    return tip, commits, inspect_commits(source, parents, lfs_storage, exclude, issues=issues, suggested_flags=suggested_flags)
