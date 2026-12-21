"""Optional lossless archival sidecar for excluded Git refs and signed commit objects.

The sidecar is kept strictly separate from native Lore history so users never
confuse archived Git objects with natively migrated Lore revisions.
"""

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .preflight import PreflightError, read_git

ARCHIVE_DIR = "excluded-archive"
ARCHIVE_NOTICE = (
    "Lossless Git archival sidecar for excluded Git refs and signed commit objects. "
    "These artifacts are NOT native Lore history and were NOT migrated into Lore."
)


def _write_json(path: Path, data: dict) -> None:
    staging = NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False)
    temporary = Path(staging.name)
    try:
        with staging:
            json.dump(data, staging, indent=2)
            staging.write("\n")
            staging.flush()
            os.fsync(staging.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _refuse_linked(path: Path) -> None:
    if path.is_symlink() or path.is_junction():
        raise PreflightError(f"Refusing linked archive path: {path}")


def _collect_object_ids(excluded_refs: dict, excluded_signatures: list[str]) -> list[str]:
    oids = set(excluded_signatures)
    for target in excluded_refs.values():
        if isinstance(target, list):
            oids.update(target)
        elif isinstance(target, str):
            oids.add(target)
    return sorted(oids)


def _bundle_refs(source: Path, excluded_refs: dict) -> dict[str, str]:
    """Return excluded real refs/* entries whose targets are commit-ish and bundleable."""
    refs = {}
    for name, target in sorted(excluded_refs.items()):
        if not name.startswith("refs/") or not isinstance(target, str):
            continue
        peeled = read_git(source, "rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}", missing_status=128)
        if peeled is not None:
            refs[name] = target
    return refs


def write_excluded_archive(
    source: Path,
    destination: Path,
    excluded_refs: dict,
    excluded_signatures: list[str],
) -> dict | None:
    """Create `<destination>/excluded-archive/` holding raw excluded Git objects and a ref bundle."""
    oids = _collect_object_ids(excluded_refs, excluded_signatures)
    if not oids:
        return None

    archive_dir = destination / ARCHIVE_DIR
    objects_dir = archive_dir / "objects"
    _refuse_linked(archive_dir)
    if archive_dir.exists():
        # Never overwrite an existing archive unless it was created cleanly; caller handles resume.
        raise PreflightError(f"Excluded archive directory already exists: {archive_dir}")
    objects_dir.mkdir(parents=True)

    (archive_dir / "README.txt").write_text(ARCHIVE_NOTICE + "\n", encoding="utf-8", newline="\n")

    raw_objects = {}
    for oid in oids:
        obj_type = read_git(source, "cat-file", "-t", oid).decode("ascii").strip()
        raw = read_git(source, "cat-file", obj_type, oid)
        rel_path = f"objects/{oid}.raw"
        out_path = archive_dir / rel_path
        out_path.write_bytes(raw)
        raw_objects[oid] = {
            "type": obj_type,
            "size": len(raw),
            "sha256": _sha256_bytes(raw),
            "file": rel_path,
        }

    bundle_info = None
    bundle_heads = _bundle_refs(source, excluded_refs)
    if bundle_heads:
        bundle_name = "excluded-refs.bundle"
        bundle_path = archive_dir / bundle_name
        read_git(source, "bundle", "create", str(bundle_path), *sorted(bundle_heads))
        bundle_info = {
            "file": bundle_name,
            "size": bundle_path.stat().st_size,
            "sha256": _sha256_file(bundle_path),
            "heads": bundle_heads,
        }

    manifest = {
        "format": 1,
        "native_lore_history": False,
        "notice": ARCHIVE_NOTICE,
        "excluded_refs": dict(sorted(excluded_refs.items())),
        "excluded_signatures": list(excluded_signatures),
        "bundle": bundle_info,
        "raw_objects": raw_objects,
    }
    manifest_path = archive_dir / "manifest.json"
    _write_json(manifest_path, manifest)
    return {
        "path": ARCHIVE_DIR,
        "manifest_sha256": _sha256_file(manifest_path),
        "native_lore_history": False,
    }


def archive_summary(destination: Path) -> dict | None:
    """Return the summary descriptor for an existing archive manifest, if present."""
    manifest_path = destination / ARCHIVE_DIR / "manifest.json"
    _refuse_linked(destination / ARCHIVE_DIR)
    _refuse_linked(manifest_path)
    if not manifest_path.is_file():
        return None
    return {
        "path": ARCHIVE_DIR,
        "manifest_sha256": _sha256_file(manifest_path),
        "native_lore_history": False,
    }


def verify_excluded_archive(
    source: Path,
    destination: Path,
    excluded_refs: dict,
    excluded_signatures: list[str],
    expected_summary: dict | None = None,
) -> list[str]:
    """Independently verify `<destination>/excluded-archive/` against `source`."""
    errors = []
    archive_dir = destination / ARCHIVE_DIR
    try:
        _refuse_linked(archive_dir)
    except PreflightError as error:
        return [str(error)]
    if not archive_dir.is_dir():
        return [f"Missing excluded archive directory: {archive_dir}"]

    for root, dirs, files in os.walk(archive_dir, followlinks=False):
        root_path = Path(root)
        for name in (*dirs, *files):
            entry = root_path / name
            if entry.is_symlink() or entry.is_junction():
                errors.append(f"Refusing linked archive entry: {entry}")
    if errors:
        return errors

    manifest_path = archive_dir / "manifest.json"
    if not manifest_path.is_file():
        return ["Missing excluded-archive/manifest.json"]
    if expected_summary is not None:
        if expected_summary.get("path") != ARCHIVE_DIR or expected_summary.get("native_lore_history") is not False:
            errors.append("Invalid excluded_archive descriptor in mapping.json")
        if _sha256_file(manifest_path) != expected_summary.get("manifest_sha256"):
            errors.append("excluded-archive/manifest.json SHA-256 differs from mapping.json")

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return [f"Could not parse excluded-archive/manifest.json: {error}"]

    if manifest.get("format") != 1 or manifest.get("native_lore_history") is not False:
        errors.append("excluded-archive/manifest.json must declare format 1 and native_lore_history=false")
    if manifest.get("excluded_refs") != dict(sorted(excluded_refs.items())):
        errors.append("excluded-archive/manifest.json excluded_refs differ from source")
    if manifest.get("excluded_signatures") != list(excluded_signatures):
        errors.append("excluded-archive/manifest.json excluded_signatures differ from source")

    expected_oids = _collect_object_ids(excluded_refs, excluded_signatures)
    raw_objects = manifest.get("raw_objects")
    if not isinstance(raw_objects, dict) or sorted(raw_objects.keys()) != expected_oids:
        errors.append("excluded-archive/manifest.json raw_objects differ from expected excluded object IDs")
        raw_objects = raw_objects if isinstance(raw_objects, dict) else {}

    objects_dir = archive_dir / "objects"
    expected_obj_files = set()
    for oid, meta in sorted(raw_objects.items()):
        rel = meta.get("file", "")
        expected_obj_files.add(rel)
        file_path = archive_dir / rel
        if rel != f"objects/{oid}.raw" or not file_path.is_file():
            errors.append(f"Excluded archive object missing or invalid path for {oid}")
            continue
        actual_type = read_git(source, "cat-file", "-t", oid).decode("ascii").strip()
        expected_bytes = read_git(source, "cat-file", actual_type, oid)
        actual_bytes = file_path.read_bytes()
        if (meta.get("type") != actual_type
                or meta.get("size") != len(expected_bytes)
                or meta.get("sha256") != _sha256_bytes(expected_bytes)
                or actual_bytes != expected_bytes):
            errors.append(f"Excluded archive object {oid} differs from source bytes or metadata")

    if objects_dir.is_dir():
        for entry in sorted(objects_dir.iterdir()):
            rel = f"objects/{entry.name}"
            if rel not in expected_obj_files:
                errors.append(f"Unexpected extra file in excluded-archive/objects: {entry.name}")

    expected_bundle_heads = _bundle_refs(source, excluded_refs)
    bundle_meta = manifest.get("bundle")
    expected_root_files = {"README.txt", "manifest.json"}
    if expected_bundle_heads:
        if not isinstance(bundle_meta, dict) or bundle_meta.get("file") != "excluded-refs.bundle":
            errors.append("excluded-archive/manifest.json is missing excluded-refs.bundle metadata")
        else:
            bundle_path = archive_dir / "excluded-refs.bundle"
            expected_root_files.add("excluded-refs.bundle")
            if not bundle_path.is_file():
                errors.append("Missing excluded-archive/excluded-refs.bundle")
            else:
                if _sha256_file(bundle_path) != bundle_meta.get("sha256") or bundle_path.stat().st_size != bundle_meta.get("size"):
                    errors.append("excluded-archive/excluded-refs.bundle size or SHA-256 mismatch")
                if bundle_meta.get("heads") != expected_bundle_heads:
                    errors.append("excluded-archive/excluded-refs.bundle manifest heads differ from source")
                try:
                    listed = read_git(source, "bundle", "list-heads", str(bundle_path)).decode("utf-8").splitlines()
                    actual_heads = {}
                    for line in listed:
                        oid, refname = line.split(" ", 1)
                        actual_heads[refname] = oid
                    if actual_heads != expected_bundle_heads:
                        errors.append("excluded-archive/excluded-refs.bundle heads differ from source")
                    read_git(source, "bundle", "verify", str(bundle_path))
                except PreflightError as error:
                    errors.append(f"excluded-archive/excluded-refs.bundle failed verification: {error}")
    elif bundle_meta is not None:
        errors.append("Unexpected bundle entry in excluded-archive/manifest.json")

    for entry in sorted(archive_dir.iterdir()):
        if entry.name == "objects":
            continue
        if entry.name not in expected_root_files:
            errors.append(f"Unexpected extra file in excluded-archive: {entry.name}")

    return errors
