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

from experiments.phase0.git_fixture import commit, commit_ids, create_git_fixture, directory_fingerprint, git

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

    def command(self, command, *arguments, source=None):
        return subprocess.run(
            [sys.executable, "-B", "-m", "git2lore", command, "--source", str(source or self.source),
             "--tip", "refs/heads/main", "--output", str(self.output), *arguments],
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
            capture_output=True, encoding="utf-8", timeout=30,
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
