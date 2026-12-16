"""Compare generated Git commits with standalone Lore CLI readback."""

import argparse
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from git_fixture import commit_ids, directory_fingerprint, git, read_snapshot
from lore_cli import LORE_BUILD, cli_events, event_data, require_cli_version

ZERO_REVISION = "0" * 64


def git_details(source, revision):
    # Query Git's pretty printer independently of the writer's raw commit parser.
    fields = "%P%x00%an%x00%ae%x00%at%x00%ai%x00%cn%x00%ce%x00%ct%x00%ci%x00%B"
    raw = git(source, "show", "--no-patch", "--no-notes", "--encoding=UTF-8", f"--format=format:{fields}", revision)
    parents, an, ae, at, ai, cn, ce, ct, ci, message = raw.decode("utf-8").split("\0", 9)
    author = f"{an} <{ae}>"
    committer = f"{cn} <{ce}>"
    return parents.split(), {
        "message": message,
        "timestamp": int(ct) * 1000,
        "created-by": author,
        "committed-by": committer,
        "git-commit": revision,
        "git-author": f"{author} {at} {ai.rsplit(' ', 1)[-1]}",
        "git-committer": f"{committer} {ct} {ci.rsplit(' ', 1)[-1]}",
    }


def materialized_paths(repository):
    paths = {}
    for root in repository.iterdir():
        if root.name == ".lore":
            continue
        for path in [root, *root.rglob("*")]:
            paths[path.relative_to(repository).as_posix()] = None if path.is_dir() else path.read_bytes()
    return paths


def sha256(data):
    return None if data is None else hashlib.sha256(data).hexdigest()


def verify_revision(report, cli, repository, source, git_revision, lore_entry, parents, number, branch):
    errors = report["errors"]
    revision = lore_entry["revision"]
    git_parents, metadata = git_details(source, git_revision)
    revision_report = {
        "git": git_revision,
        "lore": revision,
        "number": number,
        "git_parents": git_parents,
        "lore_parents": lore_entry["parent"],
        "metadata": {},
        "files": {},
    }
    report["revisions"].append(revision_report)
    if (git_parents, lore_entry["parent"]) != parents:
        errors.append(f"Revision {number}: parent chain differs")
    if lore_entry["revisionNumber"] != number:
        errors.append(f"Revision {number}: unexpected Lore revision number {lore_entry['revisionNumber']}")

    info = cli_events(cli, repository, "revision", "info", revision)
    summaries = event_data(info, "revisionInfo")
    if len(summaries) != 1 or any(summaries[0][key] != lore_entry[key] for key in lore_entry):
        errors.append(f"Revision {number}: Lore history and revision info disagree")
    stored_metadata = event_data(info, "metadata")
    observed = {entry["key"]: entry["value"] for entry in stored_metadata}
    if len(observed) != len(stored_metadata):
        errors.append(f"Revision {number}: duplicate Lore metadata keys")
    expected = {
        key: {"tagName": "numeric" if isinstance(value, int) else "string", "data": value}
        for key, value in metadata.items()
    }
    expected["branch"] = {"tagName": "context", "data": branch}
    for key, value in expected.items():
        matches = observed.get(key) == value
        revision_report["metadata"][key] = {"matches": matches, "expected": value, "lore": observed.get(key)}
        if not matches:
            errors.append(f"Revision {number}: metadata differs for {key}")

    sync = cli_events(cli, repository, "revision", "sync", revision)
    targets = event_data(sync, "revisionSyncTarget")
    if len(targets) != 1 or targets[0]["targetRevision"] != revision:
        errors.append(f"Revision {number}: Lore did not sync to the requested revision")
    before = {path.as_posix(): blob for path, blob in read_snapshot(source, git_revision).items()}
    after = materialized_paths(repository)
    verify_materialized_files(revision_report, errors, cli, repository, before, after)


def verify_materialized_files(revision_report, errors, cli, repository, before, after):
    number = revision_report["number"]
    revision = revision_report["lore"]
    revision_report["missing_paths"] = sorted(before.keys() - after.keys())
    revision_report["extra_paths"] = sorted(after.keys() - before.keys())
    if before.keys() != after.keys():
        errors.append(f"Revision {number}: materialized paths differ")

    files = sorted(path for path, blob in before.items() if blob is not None and after.get(path) is not None)
    file_info = {}
    if files:
        events = cli_events(cli, repository, "file", "info", "--revision", revision, "--", *files)
        file_info = {entry["path"]: entry for entry in event_data(events, "fileInfo")}
    for path, blob in sorted(before.items()):
        if path not in after:
            continue
        actual = after[path]
        if blob is None and actual is None:
            continue
        node = file_info.get(path, {})
        matches = blob is not None and actual == blob and node.get("mode") == 0o644 and node.get("isFile") is True
        revision_report["files"][path] = {
            "matches": matches, "git_sha256": sha256(blob), "lore_sha256": sha256(actual),
            "git_mode": "100644" if blob is not None else "040000", "lore_mode": node.get("mode"),
        }
        if not matches:
            errors.append(f"Revision {number}: file bytes, kind or mode differ for {path}")


def verify(report, cli, run):
    require_cli_version(cli)
    source = run / "git"
    lore = run / "lore"
    mapping = json.loads((run / "mapping.json").read_text(encoding="utf-8"))
    git_before = directory_fingerprint(source)
    lore_before = directory_fingerprint(lore)
    report["git_source_matches_migration"] = git_before == mapping["git_source_sha256"]
    if not report["git_source_matches_migration"]:
        report["errors"].append("Git source fingerprint differs from the migration")

    try:
        with TemporaryDirectory(prefix="git2lore-readback-") as working:
            repository = Path(working) / "lore"
            shutil.copytree(lore, repository)
            commits = commit_ids(source)
            branch_events = cli_events(cli, repository, "branch", "info", "main")
            (main_branch,) = event_data(branch_events, "branchInfo")
            history = cli_events(cli, repository, "revision", "history", "4", "--branch", "main")
            entries = event_data(history, "revisionHistoryEntry")[::-1]
            discovered = [entry["revision"] for entry in entries]
            report["git_branch"] = commits
            report["lore_branch"] = discovered
            if not discovered or main_branch["latest"] != discovered[-1]:
                report["errors"].append("Lore branch tip differs from the discovered history")
            if len(commits) != 3 or len(entries) != 3 or len(set(discovered)) != 3:
                report["errors"].append("Expected exactly three distinct revisions in each history")
                return
            paired = [{"git": commit, "lore": revision} for commit, revision in zip(commits, discovered, strict=True)]
            report["mapping_matches_history"] = mapping["revisions"] == paired
            if not report["mapping_matches_history"]:
                report["errors"].append("Git-to-Lore mapping differs from independently discovered history")
            for index, (git_revision, lore_entry) in enumerate(zip(commits, entries, strict=True)):
                git_parents = commits[index - 1:index] if index else []
                lore_parents = [discovered[index - 1], ZERO_REVISION] if index else [ZERO_REVISION, ZERO_REVISION]
                verify_revision(
                    report, cli, repository, source, git_revision, lore_entry,
                    (git_parents, lore_parents), index + 1, main_branch["id"],
                )
    finally:
        report["git_source_unchanged"] = directory_fingerprint(source) == git_before
        report["original_lore_unchanged"] = directory_fingerprint(lore) == lore_before
        for key in ("git_source_unchanged", "original_lore_unchanged"):
            if not report[key]:
                report["errors"].append(f"Verification changed an original repository: {key}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lore", required=True, type=Path, help="Path to the matching standalone Lore CLI")
    parser.add_argument("--run", required=True, type=Path, help="Fixture directory from migrate_fixture.py")
    parser.add_argument("--report", required=True, type=Path, help="New file for the JSON verification report")
    args = parser.parse_args()
    run = args.run.resolve(strict=True)
    cli = args.lore.resolve(strict=True)
    output = args.report.resolve()
    if output.is_relative_to(run / "git") or output.is_relative_to(run / "lore"):
        parser.error("The report must be outside the Git and Lore repositories")
    report = {"lore_cli_build": LORE_BUILD, "errors": [], "revisions": []}
    with output.open("x", encoding="utf-8") as destination:
        try:
            verify(report, cli, run)
        except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
            report["errors"].append(str(error))
        report["status"] = "fail" if report["errors"] else "pass"
        json.dump(report, destination, indent=2, ensure_ascii=False)
        destination.write("\n")
    print(f"{report['status'].upper()}: {len(report['revisions'])} revisions checked. Report: {output}")
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
