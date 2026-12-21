"""Interpret standard Git LFS pointers and validate local payloads."""

import hashlib
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path

from .preflight import PreflightError, read_git

POINTER_LIMIT = 1024
VERSIONS = (b"https://git-lfs.github.com/spec/v1", b"https://hawser.github.com/spec/v1")
POINTER = re.compile(rb"version ([^\n]+)\noid sha256:([a-f0-9]{64})\nsize (0|[1-9][0-9]{0,18})\n")


@dataclass(frozen=True)
class LfsPointer:
    version: str
    sha256: str
    size: int


def parse_pointer(blob):
    if len(blob) >= POINTER_LIMIT or not blob.startswith(tuple(b"version " + version for version in VERSIONS)):
        return None
    matched = POINTER.fullmatch(blob)
    if matched is None or matched[1] not in VERSIONS:
        raise PreflightError("Malformed Git LFS pointer or unsupported pointer extensions")
    return LfsPointer(matched[1].decode("ascii"), matched[2].decode("ascii"), int(matched[3]))


def lfs_storage_root(source):
    common = read_git(source, "rev-parse", "--path-format=absolute", "--git-common-dir")
    storage = read_git(source, "config", "--path", "--get", "lfs.storage", missing_status=1) or b""
    base = Path(os.fsdecode(common.rstrip(b"\r\n")))
    return (base / Path(os.fsdecode(storage.rstrip(b"\r\n") or b"lfs"))).resolve()


def lfs_objects(source):
    return (lfs_storage_root(source) / "objects").resolve()


def object_path(objects, pointer):
    oid = pointer.sha256
    return objects / oid[:2] / oid[2:4] / oid


def verify_local_object(objects, pointer):
    path = object_path(objects, pointer)
    try:
        with path.open("rb") as content:
            if os.fstat(content.fileno()).st_size != pointer.size:
                raise PreflightError(f"Local Git LFS object {pointer.sha256} has the wrong size")
            if hashlib.file_digest(content, "sha256").hexdigest() != pointer.sha256:
                raise PreflightError(f"Local Git LFS object {pointer.sha256} has the wrong SHA-256")
    except OSError as error:
        raise PreflightError(f"Local Git LFS object {pointer.sha256} is missing or unreadable: {path}") from error


def read_local_object(objects, pointer):
    path = object_path(objects, pointer)
    try:
        with path.open("rb") as content:
            data = content.read(pointer.size + 1)
    except OSError as error:
        raise PreflightError(f"Local Git LFS object {pointer.sha256} is missing or unreadable: {path}") from error
    if len(data) != pointer.size or hashlib.sha256(data).hexdigest() != pointer.sha256:
        raise PreflightError(f"Local Git LFS object {pointer.sha256} changed during migration")
    return data


def stage_local_object(objects, pointer, destination):
    path = object_path(objects, pointer)
    fingerprint = hashlib.sha256()
    size = 0
    with path.open("rb") as source, destination.open("wb") as target:
        while data := source.read(1024 * 1024):
            size += len(data)
            if size > pointer.size:
                raise PreflightError(f"Local Git LFS object {pointer.sha256} changed during migration")
            fingerprint.update(data)
            target.write(data)
    if size != pointer.size or fingerprint.hexdigest() != pointer.sha256:
        raise PreflightError(f"Local Git LFS object {pointer.sha256} changed during migration")


def provenance(pointers):
    return {oid: asdict(pointer) for oid, pointer in sorted(pointers.items())}
