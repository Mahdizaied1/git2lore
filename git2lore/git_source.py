"""Read and validate committed Git snapshots before any Lore writes."""

import io
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .lfs import LfsPointer, POINTER_LIMIT, parse_pointer, verify_local_object
from .preflight import PreflightError, linear_history, read_git, resolve_tip, tree_entries

MAX_GIT_METADATA_BYTES = 512 * 1024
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


def read_snapshot(source, commit):
    return {PurePosixPath(name): oid for name, oid in tree_entries(source, commit)}


def read_metadata(source, commit, exclude=frozenset()):
    return parse_commit(source, commit, exclude)[0]


def parse_commit(source, commit, exclude=frozenset()):
    """Return a commit's Lore metadata and whether an explicitly excluded signature was dropped."""
    raw = read_git(source, "cat-file", "commit", commit)
    if len(raw) > MAX_GIT_METADATA_BYTES or b"\0" in raw:
        raise PreflightError(f"Commit {commit} has oversized metadata or contains a NUL byte")
    try:
        headers, message = raw.decode("utf-8").split("\n\n", 1)
    except ValueError as error:
        raise PreflightError(f"Commit {commit} lacks UTF-8 metadata or a message separator") from error

    fields = {}
    key = None
    for header in headers.split("\n"):
        # Signature headers continue on lines that begin with a space.
        if header.startswith(" ") and key in SIGNATURE_HEADERS:
            continue
        key, _, value = header.partition(" ")
        if key == "parent":
            continue
        if key in SIGNATURE_HEADERS and key not in fields:
            if "signatures" not in exclude:
                raise PreflightError(
                    f"Commit {commit} is signed ({key}), and Lore cannot carry Git signatures. "
                    "Pass --exclude-signatures to migrate without them and record the signed commits "
                    "in plan.json and mapping.json"
                )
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

    return {
        "message": message,
        "timestamp": int(seconds) * 1000,
        "created-by": author[1],
        "committed-by": committer[1],
        "git-commit": commit,
        "git-author": fields["author"],
        "git-committer": fields["committer"],
    }, not SIGNATURE_HEADERS.isdisjoint(fields)


def portable_paths(snapshot, commit):
    paths = {}
    for path in snapshot:
        name = path.name
        key = unicodedata.normalize("NFC", path.as_posix()).casefold()
        if (len(name.encode("utf-8")) > 255 or name.endswith((".", " ")) or name.casefold() in {".git", ".lore"}
                or name.split(".", 1)[0].rstrip().upper() in RESERVED_NAMES
                or any(char in INVALID_PATH_CHARS or ord(char) < 32 for char in name)):
            raise PreflightError(f"Commit {commit} contains an unsupported path {path.as_posix()!r}")
        if key in paths and paths[key] != path:
            raise PreflightError(f"Commit {commit} contains colliding paths {paths[key]} and {path}")
        paths[key] = path
    return paths


def validate_transition(commit, previous, current, previous_paths, paths):
    for path in previous.keys() & current.keys():
        if (previous[path] is None) != (current[path] is None):
            raise PreflightError(f"Commit {commit} changes {path} between a directory and a file")
    for key in previous_paths.keys() & paths.keys():
        if previous_paths[key] != paths[key]:
            raise PreflightError(f"Commit {commit} changes only the case or normalization of {paths[key]}")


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


def validate_blobs(source, commit, current, checked, lfs_storage):
    unchecked = {}
    for path, blob in current.items():
        if blob is not None and blob.oid not in checked.sizes:
            unchecked[blob.oid] = path
    objects = list(unchecked)
    for start in range(0, len(objects), 256):
        batch = objects[start:start + 256]
        try:
            validated = validate_blob_batch(source, batch, lfs_storage)
        except PreflightError as error:
            for oid in batch:
                if oid in str(error):
                    raise PreflightError(f"Commit {commit}, path {unchecked[oid]}: {error}") from error
            raise PreflightError(f"Could not validate blobs for commit {commit}: {error}") from error
        checked.sizes.update(validated.sizes)
        checked.pointers.update(validated.pointers)


def inspect_commits(source, commits, lfs_storage, exclude=frozenset()):
    checked = CheckedBlobs({}, {})
    previous = {}
    previous_paths = {}
    previous_commit = None
    for commit, parents in commits.items():
        parent = parents[0] if parents else None
        if parent != previous_commit:
            previous = read_snapshot(source, parent) if parent else {}
            previous_paths = portable_paths(previous, parent)
        current = read_snapshot(source, commit)
        paths = portable_paths(current, commit)
        validate_transition(commit, previous, current, previous_paths, paths)
        if parse_commit(source, commit, exclude)[1]:
            checked.signed.append(commit)
        validate_blobs(source, commit, current, checked, lfs_storage)
        previous, previous_paths = current, paths
        previous_commit = commit
    return checked


def inspect_source(source, selection, lfs_storage, exclude=frozenset()):
    tip = resolve_tip(source, selection)
    commits = linear_history(source, tip)
    parents = {commit: commits[max(0, index - 1):index] for index, commit in enumerate(commits)}
    return tip, commits, inspect_commits(source, parents, lfs_storage, exclude)
