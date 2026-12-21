"""Exercise migration and independent verification with the pinned Lore release."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.phase0.git_fixture import (
    PGP_SIGNATURE,
    commit,
    commit_ids,
    create_git_fixture,
    directory_fingerprint,
    git,
    sign_commit,
)

ROOT = Path(__file__).resolve().parents[1]
LORE_CLI = os.environ.get("GIT2LORE_LORE_CLI")
SDK_AVAILABLE = importlib.util.find_spec("lore") is not None


@unittest.skipUnless(LORE_CLI and SDK_AVAILABLE, "Requires pinned Lore SDK and GIT2LORE_LORE_CLI")
class MigrationTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="git2lore-migration-test-")
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.source = self.workspace / "git"
        self.output = self.workspace / "out"
        create_git_fixture(self.source)

    def command(self, command, *arguments, source=None, output=None):
        return subprocess.run(
            [sys.executable, "-B", "-m", "git2lore", command, "--source", str(source or self.source),
             "--tip", "refs/heads/main", "--output", str(output or self.output), *arguments],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=180,
        )

    def commit(self, message):
        identity = ("Test Person", "test@example.invalid")
        time = "2024-06-01T12:00:00+02:30"
        commit(self.source, identity, identity, time, time, message + "\n")

    def commit_from_tree(self, message, tree, *parents):
        command = ["commit-tree", tree, "-m", message]
        for parent in parents:
            command.extend(("-p", parent))
        identity = {
            "GIT_AUTHOR_NAME": "Test Person", "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test Person", "GIT_COMMITTER_EMAIL": "test@example.invalid",
            "GIT_AUTHOR_DATE": "2024-06-01T12:00:00Z", "GIT_COMMITTER_DATE": "2024-06-01T12:00:00Z",
        }
        return git(self.source, *command, identity=identity).decode("ascii").strip()

    def set_executable(self, name, executable=True):
        # Set both bits so `git add` agrees with the index whether or not core.filemode is enabled.
        os.chmod(self.source / name, 0o755 if executable else 0o644)
        git(self.source, "add", "--", name)
        git(self.source, "update-index", "--chmod=+x" if executable else "--chmod=-x", "--", name)

    def tree_with(self, name, payload):
        (self.source / name).write_bytes(payload)
        git(self.source, "add", "--all")
        return git(self.source, "write-tree").decode("ascii").strip()

    def interrupt_after_flush(self, count, all_branches=False):
        script = """
import os
import sys
from pathlib import Path
from git2lore import lore_writer
from git2lore.migrate import migrate

original = lore_writer.flush_store
remaining = int(sys.argv[3])

def interrupted(settings, store):
    global remaining
    original(settings, store)
    remaining -= 1
    if remaining == 0:
        os._exit(83)

lore_writer.flush_store = interrupted
migrate(Path(sys.argv[1]), 'main', Path(sys.argv[2]), all_branches=sys.argv[4] == 'True')
"""
        process = subprocess.run(
            [sys.executable, "-B", "-c", script, str(self.source), str(self.output), str(count), str(all_branches)],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=90,
        )
        self.assertEqual(process.returncode, 83, process.stderr)
        self.assertTrue((self.output / "plan.json").exists())
        self.assertFalse((self.output / "mapping.json").exists())

    def lore(self, *command):
        result = subprocess.run(
            [LORE_CLI, "--offline", "--json", "--repository", str(self.output / "lore"), *command],
            cwd=self.output / "lore", capture_output=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def test_migrates_and_verifies_exact_content_with_deleted_directory_and_empty_file(self):
        (self.source / "transient").mkdir()
        (self.source / "transient" / "remove.txt").write_bytes(b"temporary")
        (self.source / "assets" / "empty.bin").write_bytes(b"")
        self.commit("Add a transient directory and an empty file")
        (self.source / "transient" / "remove.txt").unlink()
        (self.source / "transient").rmdir()
        (self.source / "stable.txt").write_bytes(b"")
        self.commit("Remove the directory and empty a file")
        (self.source / "local-only.txt").write_bytes(b"Never committed")
        source_before = directory_fingerprint(self.source)

        migration = self.command("migrate")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        mapping = json.loads(migration.stdout)
        self.assertEqual([entry["git"] for entry in mapping["revisions"]], commit_ids(self.source))
        lore_before = directory_fingerprint(self.output)

        readback = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(readback.returncode, 0, readback.stdout + readback.stderr)
        report = json.loads(readback.stdout)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(len(report["revisions"]), 5)
        self.assertEqual(report["errors"], [])
        self.assertEqual(directory_fingerprint(self.source), source_before)
        self.assertEqual(directory_fingerprint(self.output), lore_before)

        retry = self.command("migrate")
        self.assertNotEqual(retry.returncode, 0)
        self.assertIn("Output already exists", retry.stderr)
        self.assertEqual(directory_fingerprint(self.output), lore_before)

    def test_resumes_and_verifies_file_directory_replacements(self):
        path = self.source / "stable.txt"
        path.unlink()
        (path / "nested").mkdir(parents=True)
        (path / "nested" / "data").write_bytes(b"\x00nested\n")
        self.commit("Replace a file with a populated directory")
        (path / "nested" / "data").unlink()
        (path / "nested").rmdir()
        path.rmdir()
        path.write_bytes(b"regular again\n")
        self.set_executable(path.name)
        self.commit("Replace the directory with an executable file")
        before = directory_fingerprint(self.source)
        self.interrupt_after_flush(4)

        migration = self.command("migrate", "--resume", "--lore", LORE_CLI)
        self.assertEqual(migration.returncode, 0, migration.stderr)
        self.assertEqual([item["git"] for item in json.loads(migration.stdout)["revisions"]], commit_ids(self.source))
        report = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual(json.loads(report.stdout)["errors"], [])
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_preserves_case_only_renames_with_nested_edits(self):
        git(self.source, "mv", "assets", "rename-temp")
        git(self.source, "mv", "rename-temp", "Assets")
        git(self.source, "mv", "Assets/data.bin", "rename-temp")
        git(self.source, "mv", "rename-temp", "Assets/Data.bin")
        git(self.source, "mv", "stable.txt", "rename-temp")
        git(self.source, "mv", "rename-temp", "Stable.txt")
        (self.source / "Assets" / "Data.bin").write_bytes(b"\0updated\xff\r\n")
        self.set_executable("Assets/Data.bin")
        (self.source / "Assets" / "café.txt").unlink()
        (self.source / "Assets" / "added").write_bytes(b"new under moved parent\n")
        self.commit("Change spelling, contents and mode")
        before = directory_fingerprint(self.source)

        migration = self.command("migrate")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        report = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual(json.loads(report.stdout)["revisions"][-1]["files_checked"], 3)
        self.assertEqual(directory_fingerprint(self.source), before)

    def add_executable_history(self):
        (self.source / "tool.sh").write_bytes(b"#!/bin/sh\necho tool\n")
        self.set_executable("tool.sh")
        self.commit("Add an executable script")
        self.set_executable("stable.txt")
        self.commit("Make a file executable without changing it")
        self.set_executable("tool.sh", False)
        self.commit("Clear the executable bit")
        modes = [git(self.source, "ls-tree", revision, "tool.sh", "stable.txt").decode("ascii").split()[::4]
                 for revision in ("HEAD~2", "HEAD~1", "HEAD")]
        self.assertEqual(modes, [["100644", "100755"], ["100755", "100755"], ["100755", "100644"]])

    def test_preserves_executable_modes_and_mode_only_changes(self):
        self.add_executable_history()
        before = directory_fingerprint(self.source)
        migration = self.command("migrate")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        revisions = [entry["lore"] for entry in json.loads(migration.stdout)["revisions"]]
        self.assertEqual(len(set(revisions)), 6)

        report = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual(json.loads(report.stdout)["status"], "pass")
        self.assertEqual(directory_fingerprint(self.source), before)
        modes = []
        for revision in revisions[3:]:
            events = self.lore("file", "info", "--revision", revision, "--", "stable.txt", "tool.sh")
            info = {event["data"]["path"]: event["data"]["mode"] for event in events if event["tagName"] == "fileInfo"}
            modes.append([info["stable.txt"], info["tool.sh"]])
        self.assertEqual(modes, [[0o644, 0o755], [0o755, 0o755], [0o755, 0o644]])

    def test_verifier_detects_a_lost_executable_bit(self):
        self.add_executable_history()
        commits = commit_ids(self.source)
        self.output.mkdir()
        script = """
import json, sys
from pathlib import Path
from experiments.phase0.git_fixture import git
from git2lore.git_source import read_metadata, read_snapshot
from git2lore.lore_writer import write_revisions

source, output = Path(sys.argv[1]), Path(sys.argv[2])
commits = sys.argv[3:]
# Plain object IDs carry no mode, so every file is written as 0o644.
revisions = [({path: blob and blob.oid for path, blob in read_snapshot(source, cid).items()}, read_metadata(source, cid))
             for cid in commits]
hashes = write_revisions(output / "lore", revisions, read_payload=lambda oid: git(source, "cat-file", "blob", oid))
(output / "mapping.json").write_text(json.dumps({
    "format": 1, "tip": commits[-1], "revisions": [{"git": c, "lore": h} for c, h in zip(commits, hashes)],
}), encoding="utf-8")
"""
        writer = subprocess.run([sys.executable, "-B", "-c", script, str(self.source), str(self.output), *commits],
                                cwd=ROOT, capture_output=True, encoding="utf-8", timeout=90)
        self.assertEqual(writer.returncode, 0, writer.stderr)
        result = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([entry["mismatched_paths"] for entry in report["revisions"][3:]],
                         [["tool.sh"], ["stable.txt", "tool.sh"], ["stable.txt"]])
        self.assertEqual(report["revisions"][2]["mismatched_paths"], [])

    def test_records_explicitly_excluded_tags_and_notes(self):
        commits = commit_ids(self.source)
        identity = {f"GIT_{role}_{field}": value for role in ("AUTHOR", "COMMITTER") for field, value in (
            ("NAME", "Test Person"), ("EMAIL", "test@example.invalid"), ("DATE", "2024-06-01T12:00:00Z"))}
        git(self.source, "tag", "v1", commits[0])
        git(self.source, "notes", "add", "--message=Reviewed", commits[-1], identity=identity)
        notes = git(self.source, "rev-parse", "refs/notes/commits").decode("ascii").strip()
        before = directory_fingerprint(self.source)

        refused = self.command("migrate")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("--exclude-tags", refused.stderr)
        refused = self.command("migrate", "--exclude-tags")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("--exclude-notes", refused.stderr)
        self.assertFalse(self.output.exists())

        migration = self.command("migrate", "--exclude-tags", "--exclude-notes")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        excluded = {"refs/notes/commits": notes, "refs/tags/v1": commits[0]}
        self.assertEqual(json.loads(migration.stdout)["excluded_refs"], excluded)
        plan = json.loads((self.output / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["excluded_refs"], excluded)

        unflagged = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(unflagged.returncode, 1)
        self.assertIn("--exclude-tags", unflagged.stderr)
        report = self.command("verify", "--lore", LORE_CLI, "--exclude-tags", "--exclude-notes")
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual(json.loads(report.stdout)["excluded_refs"], 2)
        self.assertEqual(directory_fingerprint(self.source), before)

        git(self.source, "tag", "v2", commits[1])
        changed = self.command("verify", "--lore", LORE_CLI, "--exclude-tags", "--exclude-notes")
        self.assertEqual(changed.returncode, 1, changed.stdout + changed.stderr)
        self.assertIn("Mapping differs from independently discovered history", json.loads(changed.stdout)["errors"])

    def test_records_explicitly_excluded_signatures(self):
        commits = commit_ids(self.source)
        tree = git(self.source, "rev-parse", "HEAD^{tree}").decode("ascii").strip()
        signed = sign_commit(self.source, self.commit_from_tree("Signed", tree, commits[-1]), *PGP_SIGNATURE)
        tip = self.commit_from_tree("Unsigned child", tree, signed)
        git(self.source, "update-ref", "refs/heads/main", tip)
        before = directory_fingerprint(self.source)

        refused = self.command("migrate")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("--exclude-signatures", refused.stderr)
        self.assertFalse(self.output.exists())

        migration = self.command("migrate", "--exclude-signatures")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        mapping = json.loads(migration.stdout)
        self.assertEqual(mapping["excluded_signatures"], [signed])
        plan = json.loads((self.output / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["excluded_signatures"], [signed])
        lore_revision = next(entry["lore"] for entry in mapping["revisions"] if entry["git"] == signed)
        metadata = {event["data"]["key"]: event["data"]["value"]["data"]
                    for event in self.lore("revision", "info", lore_revision) if event["tagName"] == "metadata"}
        self.assertEqual(metadata["git-commit"], signed)
        self.assertFalse(any("SIGNATURE" in str(value) for value in metadata.values()))

        unflagged = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(unflagged.returncode, 1, unflagged.stdout + unflagged.stderr)
        self.assertIn(f"Git commit {signed} is signed. Pass --exclude-signatures as for migrate",
                      json.loads(unflagged.stdout)["errors"])
        report = self.command("verify", "--lore", LORE_CLI, "--exclude-signatures")
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual(json.loads(report.stdout)["excluded_signatures"], 1)
        self.assertEqual(directory_fingerprint(self.source), before)

        del mapping["excluded_signatures"]
        (self.output / "mapping.json").write_text(json.dumps(mapping), encoding="utf-8")
        tampered = self.command("verify", "--lore", LORE_CLI, "--exclude-signatures")
        self.assertEqual(tampered.returncode, 1, tampered.stdout + tampered.stderr)
        self.assertIn("Mapping differs from independently discovered history", json.loads(tampered.stdout)["errors"])

    def test_records_explicitly_excluded_other_refs(self):
        git(self.source, "update-ref", "refs/remotes/origin/main", commit_ids(self.source)[-1])
        before = directory_fingerprint(self.source)
        refused = self.command("migrate")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("--exclude-other-refs", refused.stderr)
        self.assertFalse(self.output.exists())

        migration = self.command("migrate", "--exclude-other-refs")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        excluded = {"refs/remotes/origin/main": commit_ids(self.source)[-1]}
        self.assertEqual(json.loads(migration.stdout)["excluded_refs"], excluded)
        report = self.command("verify", "--lore", LORE_CLI, "--exclude-other-refs")
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual(json.loads(report.stdout)["excluded_refs"], 1)
        self.assertEqual(directory_fingerprint(self.source), before)

        git(self.source, "update-ref", "refs/pull/1/head", commit_ids(self.source)[0])
        changed = self.command("verify", "--lore", LORE_CLI, "--exclude-other-refs")
        self.assertEqual(changed.returncode, 1, changed.stdout + changed.stderr)
        self.assertIn("Mapping differs from independently discovered history", json.loads(changed.stdout)["errors"])

    def test_records_and_checks_secondary_fetch_head_target(self):
        commits = commit_ids(self.source)
        publisher = self.workspace / "publisher"
        create_git_fixture(publisher)
        git(publisher, "branch", "first", commits[0])
        git(publisher, "branch", "second", commits[1])
        git(self.source, "fetch", "--quiet", str(publisher), "refs/heads/first", "refs/heads/second")
        fetch_head = self.source / ".git" / "FETCH_HEAD"
        lines = fetch_head.read_bytes().splitlines(keepends=True)
        self.assertEqual([line.split(b"\t", 1)[0].decode("ascii") for line in lines], commits[:2])
        source_before = directory_fingerprint(self.source)

        migration = self.command("migrate", "--exclude-other-refs")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        excluded = {"FETCH_HEAD": commits[:2]}
        self.assertEqual(json.loads(migration.stdout)["excluded_refs"], excluded)
        plan = json.loads((self.output / "plan.json").read_text(encoding="utf-8"))
        self.assertEqual(plan["excluded_refs"], excluded)
        report = self.command("verify", "--lore", LORE_CLI, "--exclude-other-refs")
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual(directory_fingerprint(self.source), source_before)

        lines[1] = commits[2].encode("ascii") + b"\t" + lines[1].split(b"\t", 1)[1]
        fetch_head.write_bytes(b"".join(lines))
        output_before = directory_fingerprint(self.output)
        report = self.command("verify", "--lore", LORE_CLI, "--exclude-other-refs")
        self.assertEqual(report.returncode, 1, report.stdout + report.stderr)
        self.assertIn("Mapping differs from independently discovered history", json.loads(report.stdout)["errors"])
        resume = self.command("migrate", "--resume", "--lore", LORE_CLI, "--exclude-other-refs")
        self.assertEqual(resume.returncode, 1, resume.stderr)
        self.assertIn("differs from plan.json", resume.stderr)
        self.assertEqual(directory_fingerprint(self.output), output_before)

    def test_resume_refuses_a_changed_set_of_excluded_tags(self):
        self.interrupt_after_flush(1)
        git(self.source, "tag", "late-tag")
        before = directory_fingerprint(self.output)
        result = self.command("migrate", "--resume", "--lore", LORE_CLI, "--exclude-tags")
        self.assertEqual(result.returncode, 1)
        self.assertIn("differs from plan.json", result.stderr)
        self.assertEqual(directory_fingerprint(self.output), before)

    def test_preserves_criss_cross_merges_and_a_branch_alias(self):
        base = commit_ids(self.source)[-1]
        a_tree = self.tree_with("cross.txt", b"left\n")
        a = self.commit_from_tree("Left", a_tree, base)
        b_tree = self.tree_with("cross.txt", b"right\n")
        b = self.commit_from_tree("Right", b_tree, base)
        a_merge = self.commit_from_tree("Left merges right", a_tree, a, b)
        b_merge = self.commit_from_tree("Right merges left", b_tree, b, a)
        final_tree = self.tree_with("cross.txt", b"resolved\n")
        final = self.commit_from_tree("Merge criss-cross tips", final_tree, a_merge, b_merge)
        branches = {"main": final, "right": b_merge, "right-alias": b_merge, "left-merge": a_merge}
        for name, tip in branches.items():
            git(self.source, "update-ref", f"refs/heads/{name}", tip)
        before = directory_fingerprint(self.source)

        migration = self.command("migrate", "--all-branches")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        mapping = json.loads(migration.stdout)
        self.assertEqual({name: tip["git"] for name, tip in mapping["branches"].items()}, branches)
        hashes = {item["git"]: item["lore"] for item in mapping["revisions"]}
        for revision, parents in ((a_merge, (a, b)), (b_merge, (b, a)), (final, (a_merge, b_merge))):
            events = self.lore("revision", "info", hashes[revision])
            (info,) = [event["data"] for event in events if event["tagName"] == "revisionInfo"]
            self.assertEqual(info["parent"], [hashes[parent] for parent in parents])
        report = self.command("verify", "--lore", LORE_CLI, "--all-branches")
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual(len(json.loads(report.stdout)["revisions"]), 8)
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_detects_unselected_detached_worktree_history(self):
        tree = git(self.source, "rev-parse", "HEAD^{tree}").decode("ascii").strip()
        detached = self.commit_from_tree("Detached local work", tree, "HEAD")
        worktree = self.workspace / "other checkout"
        git(self.source, "worktree", "add", "--detach", str(worktree), detached)
        before = directory_fingerprint(self.source), directory_fingerprint(worktree)

        for flags in ((), ("--all-branches",)):
            rejected = self.command("migrate", *flags)
            self.assertEqual(rejected.returncode, 1, rejected.stderr)
            self.assertIn("--exclude-other-refs", rejected.stderr)
            self.assertFalse(self.output.exists())

        flags = ("--all-branches", "--exclude-other-refs")
        result = self.command("migrate", *flags)
        self.assertEqual(result.returncode, 0, result.stderr)
        excluded = json.loads(result.stdout)["excluded_refs"]
        self.assertEqual(excluded["detached HEAD"], detached)
        self.assertIn(f"worktree/{worktree.name.replace(' ', '-')}/ORIG_HEAD", excluded)
        report = self.command("verify", "--lore", LORE_CLI, *flags)
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual((directory_fingerprint(self.source), directory_fingerprint(worktree)), before)

        git(worktree, "checkout", "--detach", "HEAD^")
        output_before = directory_fingerprint(self.output)
        report = self.command("verify", "--lore", LORE_CLI, *flags)
        self.assertEqual(report.returncode, 1, report.stdout + report.stderr)
        self.assertIn("Mapping differs from independently discovered history", json.loads(report.stdout)["errors"])
        resume = self.command("migrate", "--resume", "--lore", LORE_CLI, *flags)
        self.assertEqual(resume.returncode, 1, resume.stderr)
        self.assertIn("differs from plan.json", resume.stderr)
        self.assertEqual(directory_fingerprint(self.output), output_before)

    def test_verifier_detects_wrong_metadata_bytes_and_mapping(self):
        migration = self.command("migrate")
        self.assertEqual(migration.returncode, 0, migration.stderr)

        other = self.workspace / "different-source"
        create_git_fixture(other)
        author, committer = ("Zoe Example", "zoe@example.invalid"), ("Jan Example", "jan@example.invalid")
        previous = git(other, "rev-parse", "HEAD~1").decode("ascii").strip()
        git(other, "read-tree", "--reset", "-u", previous)
        git(other, "update-ref", "refs/heads/main", previous)
        (other / "remove.txt").unlink()
        (other / "assets" / "café.txt").write_bytes(b"different bytes")
        commit(other, author, committer, "2024-03-04T05:06:07+00:00", "2024-03-04T08:10:11+02:00", "Different\n")

        result = self.command("verify", "--lore", LORE_CLI, source=other)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertIn("Mapping differs from independently discovered history", report["errors"])
        self.assertIn("message", report["revisions"][-1]["metadata_mismatches"])
        self.assertIn("assets/café.txt", report["revisions"][-1]["mismatched_paths"])

    def test_refuses_lfs_pointer_and_nested_output_without_source_changes(self):
        (self.source / "pointer.dat").write_bytes(
            b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 123\n"
        )
        self.commit("Add an LFS pointer")
        source_before = directory_fingerprint(self.source)
        rejected = self.command("migrate")
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("pointer.dat", rejected.stderr)
        self.assertIn("Local Git LFS object", rejected.stderr)
        self.assertFalse(self.output.exists())

        self.output = self.source / "nested"
        rejected = self.command("migrate")
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("outside the source repository", rejected.stderr)
        self.assertEqual(directory_fingerprint(self.source), source_before)

    def test_verifies_resolved_lfs_with_only_source_pointer(self):
        asset = bytes(range(256)) * 4096
        sha256 = hashlib.sha256(asset).hexdigest()
        pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{sha256}\nsize {len(asset)}\n"
        (self.source / "asset.bin").write_bytes(pointer.encode("ascii"))
        git(self.source, "config", "lfs.storage", "custom-lfs")
        self.commit("Add a local LFS asset")
        path = self.source / ".git" / "custom-lfs" / "objects" / sha256[:2] / sha256[2:4] / sha256
        path.parent.mkdir(parents=True)
        path.write_bytes(b"x")
        rejected = self.command("migrate")
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("wrong size", rejected.stderr)
        self.assertFalse(self.output.exists())
        path.write_bytes(b"x" * len(asset))
        rejected = self.command("migrate")
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("wrong SHA-256", rejected.stderr)
        self.assertFalse(self.output.exists())

        path.write_bytes(asset)
        before = directory_fingerprint(self.source)
        migration = self.command("migrate")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        mapping = json.loads(migration.stdout)
        self.assertEqual(list(mapping["lfs"].values()), [{
            "version": "https://git-lfs.github.com/spec/v1", "sha256": sha256, "size": len(asset),
        }])
        self.assertEqual(directory_fingerprint(self.source), before)

        path.unlink()
        report = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual(json.loads(report.stdout)["lfs_objects_checked"], 1)

    def test_refuses_lfs_extension_before_output(self):
        (self.source / "pointer.dat").write_bytes(
            b"version https://git-lfs.github.com/spec/v1\next-1-example data\noid sha256:" + b"0" * 64 + b"\nsize 1\n"
        )
        self.commit("Add an extended pointer")
        result = self.command("migrate")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unsupported pointer extensions", result.stderr)
        self.assertFalse(self.output.exists())

    def test_refuses_case_collisions_before_creating_output(self):
        base = commit_ids(self.source)[-1]
        blob = git(self.source, "rev-parse", "HEAD:stable.txt").strip()
        records = [b"100644 blob " + blob + b"\t" + name for name in (b"File.txt", b"file.txt")]
        payload = b"\0".join(records) + b"\0"
        tree = git(self.source, "mktree", "-z", payload=payload).decode("ascii").strip()
        tip = self.commit_from_tree("Case collision", tree, base)
        git(self.source, "update-ref", "refs/heads/main", tip)
        result = self.command("migrate")
        self.assertEqual(result.returncode, 1)
        self.assertIn("colliding paths", result.stderr)
        self.assertFalse(self.output.exists())

    def test_streams_large_git_and_lfs_payloads_with_many_paths(self):
        stress = os.environ.get("GIT2LORE_STRESS") == "1"
        git_mib, lfs_mib, small_files = (64, 48, 1024) if stress else (12, 9, 132)
        payload = bytes(range(256)) * (git_mib * 1024 * 1024 // 256)
        (self.source / "large.bin").write_bytes(payload)
        self.set_executable("large.bin")
        lfs_payload = bytes(reversed(range(256))) * (lfs_mib * 1024 * 1024 // 256)
        digest = hashlib.sha256(lfs_payload).hexdigest()
        pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest}\nsize {len(lfs_payload)}\n"
        (self.source / "large-lfs.bin").write_text(pointer, encoding="ascii", newline="\n")
        cache = self.source / ".git" / "lfs" / "objects" / digest[:2] / digest[2:4] / digest
        cache.parent.mkdir(parents=True)
        cache.write_bytes(lfs_payload)
        for index in range(small_files):
            name = f"long-descriptive-name-for-small-binary-asset-number-{index:04}.bin"
            (self.source / "assets" / name).write_bytes(index.to_bytes(2, "big"))
        self.commit("Add an ordinary binary, an LFS object and many small files")
        before = directory_fingerprint(self.source)

        migration = self.command("migrate")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        result = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["revisions"][-1]["files_checked"], small_files + 5)
        self.assertEqual(report["lfs_objects_checked"], 1)
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_preserves_branches_alias_and_both_merge_parents(self):
        base = commit_ids(self.source)[-1]
        feature_tree = self.tree_with("feature.bin", b"feature\0\xff")
        feature = self.commit_from_tree("Feature", feature_tree, base)
        (self.source / "feature.bin").unlink()
        main_tree = self.tree_with("main-only.txt", b"main")
        main = self.commit_from_tree("Main", main_tree, base)
        merged_tree = self.tree_with("feature.bin", b"feature\0\xff")
        merged = self.commit_from_tree("Merge feature", merged_tree, main, feature)
        detached = self.commit_from_tree("Deleted side branch", feature_tree, base)
        last = self.commit_from_tree("Merge deleted branch", merged_tree, merged, detached)
        git(self.source, "update-ref", "refs/heads/main", last)
        git(self.source, "update-ref", "refs/heads/feature/assets", feature)
        git(self.source, "update-ref", "refs/heads/alias", feature)
        before = directory_fingerprint(self.source)

        self.interrupt_after_flush(5, all_branches=True)
        migration = self.command("migrate", "--all-branches", "--resume", "--lore", LORE_CLI)
        self.assertEqual(migration.returncode, 0, migration.stderr)
        mapping = json.loads(migration.stdout)
        self.assertEqual(mapping["branches"]["main"]["git"], last)
        self.assertEqual(mapping["branches"]["feature/assets"], mapping["branches"]["alias"])
        self.assertEqual(mapping["branches"]["alias"]["git"], feature)
        self.assertTrue(any(entry["git"] == detached and entry["branch"].startswith("git2lore-")
                            for entry in mapping["revisions"]))
        lore_before = directory_fingerprint(self.output)
        verification = self.command("verify", "--all-branches", "--lore", LORE_CLI)
        self.assertEqual(verification.returncode, 0, verification.stdout + verification.stderr)
        self.assertEqual(len(json.loads(verification.stdout)["revisions"]), 8)
        self.assertEqual(directory_fingerprint(self.source), before)
        self.assertEqual(directory_fingerprint(self.output), lore_before)

    def test_excludes_signatures_from_a_signed_merge_across_branches(self):
        base = commit_ids(self.source)[-1]
        feature_tree = self.tree_with("feature.txt", b"feature")
        feature = self.commit_from_tree("Feature", feature_tree, base)
        merged = sign_commit(self.source, self.commit_from_tree("Merge pull request", feature_tree, base, feature),
                             *PGP_SIGNATURE)
        git(self.source, "update-ref", "refs/heads/main", merged)
        git(self.source, "update-ref", "refs/heads/feature", feature)
        before = directory_fingerprint(self.source)

        refused = self.command("migrate", "--all-branches")
        self.assertEqual(refused.returncode, 1)
        self.assertIn(f"Commit {merged} is signed", refused.stderr)
        migration = self.command("migrate", "--all-branches", "--exclude-signatures")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        self.assertEqual(json.loads(migration.stdout)["excluded_signatures"], [merged])
        verification = self.command("verify", "--all-branches", "--exclude-signatures", "--lore", LORE_CLI)
        self.assertEqual(verification.returncode, 0, verification.stdout + verification.stderr)
        report = json.loads(verification.stdout)
        self.assertEqual((len(report["revisions"]), report["excluded_signatures"]), (5, 1))
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_resumes_after_interruption_before_lore_initialization(self):
        script = """
import os, sys
from pathlib import Path
from git2lore import lore_writer
from git2lore.migrate import migrate

lore_writer.create_repository = lambda settings: os._exit(84)
migrate(Path(sys.argv[1]), "main", Path(sys.argv[2]))
"""
        before = directory_fingerprint(self.source)
        stopped = subprocess.run([sys.executable, "-B", "-c", script, str(self.source), str(self.output)],
                                 cwd=ROOT, capture_output=True, encoding="utf-8", timeout=90)
        self.assertEqual(stopped.returncode, 84, stopped.stderr)
        self.assertTrue((self.output / "plan.json").is_file())
        self.assertEqual(list((self.output / "lore").iterdir()), [])

        resumed = self.command("migrate", "--resume", "--lore", LORE_CLI)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        report = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)
        self.assertEqual(len(json.loads(report.stdout)["revisions"]), len(commit_ids(self.source)))
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_case_changing_file_directory_replacements_and_blob_reuse(self):
        (self.source / "Item").write_bytes(b"original-payload\n" * 100)
        (self.source / "copy-a.bin").write_bytes(b"shared-blob\x00\xff" * 64)
        self.commit("Add Item file and shared blob")
        (self.source / "Item").unlink()
        (self.source / "item").mkdir()
        (self.source / "item" / "sub.txt").write_bytes(b"inside replaced directory\n")
        (self.source / "copy-b.bin").write_bytes(b"shared-blob\x00\xff" * 64)
        self.commit("Replace file Item with dir item and duplicate blob")
        (self.source / "item" / "sub.txt").unlink()
        (self.source / "item").rmdir()
        (self.source / "ITEM").write_bytes(b"back to file\n")
        self.set_executable("copy-b.bin")
        self.commit("Replace dir item with file ITEM and flip executable bit")
        before = directory_fingerprint(self.source)

        migration = self.command("migrate")
        self.assertEqual(migration.returncode, 0, migration.stderr)
        verification = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(verification.returncode, 0, verification.stdout + verification.stderr)
        report = json.loads(verification.stdout)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(len(report["revisions"]), len(commit_ids(self.source)))
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_fresh_migration_refuses_lore_directory_created_during_setup(self):
        script = """
import sys
from pathlib import Path
from git2lore import lore_writer
from git2lore.migrate import migrate
from git2lore.preflight import PreflightError

original = lore_writer.write_graph

def create_external_directory(repository, *args, **kwargs):
    repository.mkdir()
    (repository / "unexpected").write_bytes(b"leave this directory alone")
    return original(repository, *args, **kwargs)

lore_writer.write_graph = create_external_directory
try:
    migrate(Path(sys.argv[1]), "main", Path(sys.argv[2]))
except PreflightError as error:
    print(error, file=sys.stderr)
    raise SystemExit(1)
"""
        before = directory_fingerprint(self.source)
        result = subprocess.run([sys.executable, "-B", "-c", script, str(self.source), str(self.output)],
                                cwd=ROOT, capture_output=True, encoding="utf-8", timeout=90)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Migration failed", result.stderr)
        self.assertEqual(list((self.output / "lore").iterdir()), [self.output / "lore" / "unexpected"])
        self.assertEqual((self.output / "lore" / "unexpected").read_bytes(), b"leave this directory alone")
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_resumes_abruptly_stopped_write_and_retains_checkpointed_revision(self):
        source_before = directory_fingerprint(self.source)
        self.interrupt_after_flush(1)
        events = self.lore("revision", "history", "2", "--branch", "main")
        persisted = [event["data"]["revision"] for event in events if event["tagName"] == "revisionHistoryEntry"]
        self.assertEqual(len(persisted), 1)

        before = directory_fingerprint(self.output)
        mismatch = self.command("migrate", "--resume", "--lore", LORE_CLI, "--tip", "HEAD~1")
        self.assertEqual(mismatch.returncode, 1)
        self.assertIn("differs from plan.json", mismatch.stderr)
        self.assertEqual(directory_fingerprint(self.output), before)

        resumed = self.command("migrate", "--resume", "--lore", LORE_CLI)
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        revisions = json.loads(resumed.stdout)["revisions"]
        self.assertEqual(revisions[0]["lore"], persisted[0])
        self.assertEqual([entry["git"] for entry in revisions], commit_ids(self.source))
        report = self.command("verify", "--lore", LORE_CLI)
        self.assertEqual(report.returncode, 0, report.stdout + report.stderr)

        completed = directory_fingerprint(self.output)
        retry = self.command("migrate", "--resume", "--lore", LORE_CLI)
        self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
        self.assertEqual(json.loads(retry.stdout), json.loads(resumed.stdout))
        self.assertEqual(directory_fingerprint(self.output), completed)
        self.assertEqual(directory_fingerprint(self.source), source_before)

    def test_rejects_unexpected_branch_on_resume(self):
        self.interrupt_after_flush(1)
        self.lore("revision", "sync", "main@LATEST")
        self.lore("branch", "create", "unexpected")
        before = directory_fingerprint(self.output)
        result = self.command("migrate", "--resume", "--lore", LORE_CLI)
        self.assertEqual(result.returncode, 1)
        self.assertIn("branch names differ", result.stderr)
        self.assertEqual(directory_fingerprint(self.output), before)

    def test_resume_does_not_follow_a_link_into_the_git_source(self):
        self.output.mkdir()
        target = self.source / "unwritten-lock"
        try:
            (self.output / ".git2lore.lock").symlink_to(target)
        except OSError as error:
            self.skipTest(f"Cannot create a symlink in this environment: {error}")
        before = directory_fingerprint(self.source)
        result = self.command("migrate", "--resume", "--lore", LORE_CLI)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Refusing linked migration state", result.stderr)
        self.assertFalse(target.exists())
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_refuses_octopus_merge_before_output(self):
        base = commit_ids(self.source)[-1]
        tree = git(self.source, "rev-parse", "HEAD^{tree}").decode("ascii").strip()
        branches = [self.commit_from_tree(f"Side {index}", tree, base) for index in range(3)]
        merge = self.commit_from_tree("Octopus", tree, *branches)
        git(self.source, "update-ref", "refs/heads/main", merge)
        result = self.command("migrate", "--all-branches")
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"Octopus merge {merge}", result.stderr)
        self.assertFalse(self.output.exists())

    def test_progress_and_quiet_flags_keep_stdout_json(self):
        migrated = self.command("migrate", "--progress")
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        self.assertEqual(len(json.loads(migrated.stdout)["revisions"]), 3)
        self.assertIn("[git2lore] preflight:", migrated.stderr)
        self.assertIn("[git2lore] migrate: 3/3 (100%)", migrated.stderr)

        verified = self.command("verify", "--lore", LORE_CLI, "--progress")
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        self.assertEqual(json.loads(verified.stdout)["status"], "pass")
        self.assertIn("[git2lore] verify: 3/3 (100%)", verified.stderr)

        quiet_out = self.workspace / "quiet_out"
        quiet_mig = self.command("migrate", "--quiet", output=quiet_out)
        self.assertEqual(quiet_mig.returncode, 0, quiet_mig.stderr)
        self.assertEqual(quiet_mig.stderr, "")
        self.assertEqual(len(json.loads(quiet_mig.stdout)["revisions"]), 3)

    def test_tricky_branch_names_and_message_variants(self):
        base = commit_ids(self.source)[-1]
        hex_branch = "0123456789abcdef" * 2 + "fedcba9876543210" * 2
        for idx, msg in enumerate(("", "unicode café\n", "two\n\nlines\n")):
            (self.source / f"m{idx}.txt").write_text(f"msg {idx}\n", encoding="utf-8")
            git(self.source, "add", f"m{idx}.txt")
            identity = {
                "GIT_AUTHOR_NAME": "Edge Tester", "GIT_AUTHOR_EMAIL": "edge@example.invalid",
                "GIT_COMMITTER_NAME": "Edge Tester", "GIT_COMMITTER_EMAIL": "edge@example.invalid",
                "GIT_AUTHOR_DATE": f"2024-07-0{idx + 1}T12:00:00Z", "GIT_COMMITTER_DATE": f"2024-07-0{idx + 1}T12:00:00Z",
            }
            git(self.source, "commit", "--quiet", "--allow-empty-message", "-m", msg, identity=identity)
        tip = commit_ids(self.source)[-1]
        for branch_name in ("feature/sub", "v1.0.0", "feat@1", hex_branch):
            git(self.source, "branch", branch_name, base if branch_name == "v1.0.0" else tip)
        before = directory_fingerprint(self.source)

        migrated = self.command("migrate", "--all-branches")
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        verified = self.command("verify", "--all-branches", "--lore", LORE_CLI)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        report = json.loads(verified.stdout)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(len(report["revisions"]), 6)
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_linked_worktree_root_ref_change_fails_verify_and_resume(self):
        linked = self.workspace / "wt-side"
        base = commit_ids(self.source)[-1]
        git(self.source, "worktree", "add", "--quiet", "-b", "wt-branch", str(linked), base)
        git(linked, "reset", "--quiet", "--hard", "HEAD")

        refused = self.command("migrate", "--all-branches")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("worktree/", refused.stderr)
        self.assertFalse(self.output.exists())

        migrated = self.command("migrate", "--all-branches", "--exclude-other-refs")
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        verified = self.command("verify", "--all-branches", "--exclude-other-refs", "--lore", LORE_CLI)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)

        # Mutate the linked worktree's ORIG_HEAD and confirm verify and resume detect it.
        wt_orig = Path(git(linked, "rev-parse", "--path-format=absolute", "--git-path", "ORIG_HEAD").decode("utf-8").strip())
        wt_orig.write_text(commit_ids(self.source)[0] + "\n", encoding="ascii")
        bad_verify = self.command("verify", "--all-branches", "--exclude-other-refs", "--lore", LORE_CLI)
        self.assertEqual(bad_verify.returncode, 1)
        self.assertIn("Mapping differs", json.loads(bad_verify.stdout)["errors"][0])
        bad_resume = self.command("migrate", "--all-branches", "--exclude-other-refs", "--resume", "--lore", LORE_CLI)
        self.assertEqual(bad_resume.returncode, 1)
        self.assertIn("differs from plan.json", bad_resume.stderr)
