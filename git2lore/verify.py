"""Compare committed Git state against independent Lore CLI readback."""

import hashlib
import json
import os
import shutil
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, TemporaryFile

from .graph import branch_plan, graph_mapping
from .lfs import POINTER_LIMIT, parse_pointer, provenance
from .lore_cli import LORE_BUILD, cli_events, event_data, require_cli_version
from .preflight import linear_history, read_git, resolve_tip, tree_entries

ZERO_HASH = "0" * 64


def git_details(source, commit):
    # Git's pretty printer provides a separate metadata path from the writer's header parser.
    fields = "%P%x00%an%x00%ae%x00%at%x00%ai%x00%cn%x00%ce%x00%ct%x00%ci%x00%B"
    raw = read_git(source, "show", "--no-patch", "--no-notes", "--encoding=UTF-8", f"--format=format:{fields}", commit)
    parents, an, ae, at, ai, cn, ce, ct, ci, message = raw.decode("utf-8").split("\0", 9)
    author, committer = f"{an} <{ae}>", f"{cn} <{ce}>"
    return parents.split(), {
        "message": message,
        "timestamp": int(ct) * 1000,
        "created-by": author,
        "committed-by": committer,
        "git-commit": commit,
        "git-author": f"{author} {at} {ai.rsplit(' ', 1)[-1]}",
        "git-committer": f"{committer} {ct} {ci.rsplit(' ', 1)[-1]}",
    }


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


def compare_metadata(report, cli, repository, source, commit, entry, branch, parents, number, info=None):
    git_parents, expected = git_details(source, commit)
    revision = entry["revision"]
    if (git_parents, entry["parent"]) != parents or entry["revisionNumber"] != number:
        report["errors"].append(f"Revision {number}: unexpected parent chain or revision number")
    if info is None:
        info = cli_events(cli, repository, "revision", "info", revision)
    summaries = event_data(info, "revisionInfo")
    if len(summaries) != 1 or any(summaries[0].get(key) != entry[key] for key in entry):
        report["errors"].append(f"Revision {number}: Lore history and revision info disagree")
    records = event_data(info, "metadata")
    observed = {record["key"]: record["value"] for record in records}
    expected = {
        key: {"tagName": "numeric" if isinstance(value, int) else "string", "data": value}
        for key, value in expected.items()
    }
    expected["branch"] = {"tagName": "context", "data": branch}
    mismatched = sorted(key for key, value in expected.items() if observed.get(key) != value)
    if mismatched or len(observed) != len(records):
        report["errors"].append(f"Revision {number}: metadata mismatch or duplicate keys {mismatched}")
    return mismatched


def lore_file_info(cli, repository, revision, paths):
    result = {}
    # Bound argv for Windows when a snapshot has many or long paths.
    pending, characters = [], 0
    for path in paths:
        pending.append(path)
        characters += len(path) + 3
        if characters >= 4096:
            events = cli_events(cli, repository, "file", "info", "--revision", revision, "--", *pending)
            result.update((event["path"], event) for event in event_data(events, "fileInfo"))
            pending, characters = [], 0
    if pending:
        events = cli_events(cli, repository, "file", "info", "--revision", revision, "--", *pending)
        result.update((event["path"], event) for event in event_data(events, "fileInfo"))
    return result


def source_digest(source, oid, pointers):
    # cat-file writes directly to a temporary file so large payloads stay out of Python memory.
    with TemporaryFile() as blob:
        read_git(source, "cat-file", "blob", oid, stdout=blob)
        size = blob.seek(0, os.SEEK_END)
        blob.seek(0)
        pointer = parse_pointer(blob.read(POINTER_LIMIT)) if size < POINTER_LIMIT else None
        if pointer is not None:
            pointers[oid] = pointer
            return bytes.fromhex(pointer.sha256), pointer.size
        blob.seek(0)
        return hashlib.file_digest(blob, "sha256").digest(), size


def compare_files(report, cli, repository, source, commit, revision, git_digests, pointers, number):
    sync = cli_events(cli, repository, "revision", "sync", revision)
    targets = event_data(sync, "revisionSyncTarget")
    if len(targets) != 1 or targets[0].get("targetRevision") != revision:
        report["errors"].append(f"Revision {number}: sync did not select the requested revision")
    expected = dict(tree_entries(source, commit))
    seen = materialized_paths(repository)
    missing = sorted(expected.keys() - seen.keys())
    extra = sorted(seen.keys() - expected.keys())
    if missing or extra:
        report["errors"].append(f"Revision {number}: materialized paths differ")
    paths = sorted(path for path, oid in expected.items() if oid is not None and seen.get(path) == "file")
    info = lore_file_info(cli, repository, revision, paths)
    mismatched = []
    for path, oid in expected.items():
        if path not in seen:
            continue
        if oid is None:
            if seen[path] != "tree":
                mismatched.append(path)
            continue
        if seen[path] != "file" or info.get(path, {}).get("mode") != 0o644:
            mismatched.append(path)
            continue
        if oid not in git_digests:
            git_digests[oid] = source_digest(source, oid, pointers)
        digest, size = git_digests[oid]
        with (repository / PurePosixPath(path)).open("rb") as actual:
            if os.fstat(actual.fileno()).st_size != size or hashlib.file_digest(actual, "sha256").digest() != digest:
                mismatched.append(path)
    if mismatched:
        report["errors"].append(f"Revision {number}: file bytes, kind or mode differ")
    return {"files_checked": len(paths), "missing_paths": missing, "extra_paths": extra, "mismatched_paths": sorted(mismatched)}


def compare_mapping(report, actual, expected, pointers):
    if pointers:
        expected["lfs"] = provenance(pointers)
        report["lfs_objects_checked"] = len(pointers)
    if actual != expected:
        report["errors"].append("Mapping differs from independently discovered history")


def discover_revisions(cli, repository, expected_commits, tips):
    """Find the persisted Git identities by following native Lore parent hashes."""
    pending = list(tips)
    by_hash = {}
    hashes = {}
    while pending:
        revision = pending.pop()
        if revision == ZERO_HASH or revision in by_hash:
            continue
        info = cli_events(cli, repository, "revision", "info", revision)
        (entry,) = event_data(info, "revisionInfo")
        ids = [item["value"]["data"] for item in event_data(info, "metadata") if item["key"] == "git-commit"]
        if (entry["revision"] != revision or len(ids) != 1
                or ids[0] not in expected_commits or ids[0] in hashes):
            raise ValueError(f"Unexpected or duplicate Git identity at Lore revision {revision}")
        hashes[ids[0]] = revision
        by_hash[revision] = entry, info
        pending.extend(entry["parent"])
    return hashes, by_hash


def verify_committed_revisions(report, cli, repository, source, plan, hashes, by_hash, branch_info):
    git_digests = {}
    pointers = {}
    numbers = {}
    for commit, parents in plan.parents.items():
        if commit not in hashes:
            continue
        revision = hashes[commit]
        entry, info = by_hash[revision]
        number = max((numbers[parent] for parent in parents), default=0) + 1
        numbers[commit] = number
        lore_parents = [hashes[parent] for parent in parents] + [ZERO_HASH] * (2 - len(parents))
        metadata = compare_metadata(report, cli, repository, source, commit, entry,
                                    branch_info[plan.owners[commit]]["id"], (list(parents), lore_parents), number, info)
        files = compare_files(report, cli, repository, source, commit, revision, git_digests, pointers, number)
        report["revisions"].append({"git": commit, "lore": revision, "metadata_mismatches": metadata, **files})
    return pointers


def verify_graph(source, selection, output, cli):
    plan = branch_plan(source, selection)
    report = {"status": "fail", "tip": plan.tip, "lore_cli_build": LORE_BUILD, "errors": [], "revisions": []}
    manifest = json.loads((output / "mapping.json").read_text(encoding="utf-8"))
    with TemporaryDirectory(prefix="git2lore-verify-graph-") as temporary:
        repository = Path(temporary)
        shutil.copytree(output / "lore" / ".lore", repository / ".lore")
        listed = event_data(cli_events(cli, repository, "branch", "list"), "branchListEntry")
        branch_info = {entry["name"]: entry for entry in listed if not entry.get("archived")}
        if branch_info.keys() != plan.branches.keys() | set(plan.owners.values()):
            report["errors"].append("Lore branch names differ from the planned Git branches and internal lines")
            return report
        try:
            hashes, by_hash = discover_revisions(cli, repository, plan.parents,
                                                 (branch_info[name]["latest"] for name in plan.branches))
        except ValueError as error:
            report["errors"].append(str(error))
            return report
        if hashes.keys() != plan.parents.keys():
            report["errors"].append("Lore branches do not reach the complete selected Git graph")
            return report
        if any(branch_info[name]["latest"] != hashes[tip] for name, tip in plan.branches.items()):
            report["errors"].append("A Lore branch tip differs from its Git branch tip")
        pointers = verify_committed_revisions(report, cli, repository, source, plan, hashes, by_hash, branch_info)
        compare_mapping(report, manifest, graph_mapping(plan, hashes), pointers)
    if not report["errors"]:
        report["status"] = "pass"
    return report


def verify(source, selection, output, cli, all_branches=False):
    require_cli_version(cli)
    if all_branches:
        return verify_graph(source, selection, output, cli)
    tip = resolve_tip(source, selection)
    commits = linear_history(source, tip)
    manifest = json.loads((output / "mapping.json").read_text(encoding="utf-8"))
    report = {"status": "fail", "tip": tip, "lore_cli_build": LORE_BUILD, "errors": [], "revisions": []}

    with TemporaryDirectory(prefix="git2lore-verify-") as temporary:
        repository = Path(temporary)
        shutil.copytree(output / "lore" / ".lore", repository / ".lore")
        (branch,) = event_data(cli_events(cli, repository, "branch", "info", "main"), "branchInfo")
        history = cli_events(cli, repository, "revision", "history", str(len(commits) + 1), "--branch", "main")
        entries = event_data(history, "revisionHistoryEntry")[::-1]
        hashes = [entry["revision"] for entry in entries]
        if not hashes or branch["latest"] != hashes[-1] or len(hashes) != len(commits) or len(set(hashes)) != len(hashes):
            report["errors"].append("Lore branch tip or history length differs from the selected Git history")
            return report

        expected = {
            "format": 1, "tip": tip,
            "revisions": [{"git": git, "lore": lore} for git, lore in zip(commits, hashes, strict=True)],
        }
        git_digests = {}
        pointers = {}
        for index, (commit, entry) in enumerate(zip(commits, entries, strict=True)):
            number = index + 1
            revision = entry["revision"]
            parents = (commits[max(0, index - 1):index], [hashes[index - 1] if index else ZERO_HASH, ZERO_HASH])
            metadata = compare_metadata(report, cli, repository, source, commit, entry, branch["id"], parents, number)
            files = compare_files(report, cli, repository, source, commit, revision, git_digests, pointers, number)
            report["revisions"].append({"git": commit, "lore": revision, "metadata_mismatches": metadata, **files})
        compare_mapping(report, manifest, expected, pointers)

    if not report["errors"]:
        report["status"] = "pass"
    return report
