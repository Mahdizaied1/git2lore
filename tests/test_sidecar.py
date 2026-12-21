"""Test optional lossless non-native archival sidecar (--archive-excluded)."""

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
    commit_ids,
    create_git_fixture,
    directory_fingerprint,
    git,
    sign_commit,
)

ROOT = Path(__file__).resolve().parents[1]
LORE_CLI = os.environ.get("GIT2LORE_LORE_CLI")
SDK_AVAILABLE = importlib.util.find_spec("lore") is not None
IDENTITY = {
    "GIT_AUTHOR_NAME": "Sidecar Test", "GIT_AUTHOR_EMAIL": "sidecar@example.invalid",
    "GIT_COMMITTER_NAME": "Sidecar Test", "GIT_COMMITTER_EMAIL": "sidecar@example.invalid",
    "GIT_AUTHOR_DATE": "2024-08-01T12:00:00Z", "GIT_COMMITTER_DATE": "2024-08-01T12:00:00Z",
}


@unittest.skipUnless(LORE_CLI and SDK_AVAILABLE, "Requires pinned Lore SDK and GIT2LORE_LORE_CLI")
class SidecarArchiveTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="git2lore-sidecar-")
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.source = self.workspace / "git"
        self.output = self.workspace / "out"
        create_git_fixture(self.source)

    def run_cli(self, *args, output=None):
        return subprocess.run(
            [sys.executable, "-B", "-m", "git2lore", *args,
             "--source", str(self.source), "--tip", "refs/heads/main",
             "--output", str(output or self.output)],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=180,
        )

    def test_archives_and_independently_verifies_excluded_refs_and_signed_commit(self):
        commits = commit_ids(self.source)
        signed = sign_commit(self.source, commits[-1], *PGP_SIGNATURE)
        git(self.source, "update-ref", "refs/heads/main", signed)
        git(self.source, "read-tree", "--reset", "-u", signed)
        git(self.source, "tag", "v1.0-light", commits[0])
        git(self.source, "tag", "--annotate", "--message=Release note", "v2.0-ann", signed, identity=IDENTITY)
        ann_oid = git(self.source, "rev-parse", "refs/tags/v2.0-ann").decode("ascii").strip()
        git(self.source, "notes", "add", "--message=Audit note", signed, identity=IDENTITY)
        git(self.source, "update-ref", "refs/remotes/origin/main", signed)

        linked = self.workspace / "wt-side"
        git(self.source, "worktree", "add", "--quiet", "-b", "wt-branch", str(linked), commits[0])
        git(linked, "reset", "--quiet", "--hard", "HEAD")

        before = directory_fingerprint(self.source)
        flags = ("--all-branches", "--exclude-tags", "--exclude-notes", "--exclude-signatures", "--exclude-other-refs", "--archive-excluded")
        migrated = self.run_cli("migrate", *flags)
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        mapping = json.loads(migrated.stdout)
        self.assertEqual(mapping["excluded_archive"]["path"], "excluded-archive")
        self.assertFalse(mapping["excluded_archive"]["native_lore_history"])

        archive = self.output / "excluded-archive"
        manifest = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
        self.assertFalse(manifest["native_lore_history"])
        self.assertIn("NOT native Lore history", (archive / "README.txt").read_text(encoding="utf-8"))
        self.assertEqual(manifest["excluded_signatures"], [signed])
        # Exact raw signed commit and annotated tag object bytes preserved!
        self.assertEqual((archive / "objects" / f"{signed}.raw").read_bytes(), git(self.source, "cat-file", "commit", signed))
        self.assertEqual((archive / "objects" / f"{ann_oid}.raw").read_bytes(), git(self.source, "cat-file", "tag", ann_oid))
        self.assertTrue((archive / "excluded-refs.bundle").is_file())

        # Positive verify passes and source remains completely unchanged.
        verified = self.run_cli("verify", "--lore", LORE_CLI, *flags)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        report = json.loads(verified.stdout)
        self.assertEqual(report["status"], "pass")
        self.assertTrue(report["excluded_archive_verified"])
        self.assertEqual(directory_fingerprint(self.source), before)

        # Resume refuses toggling --archive-excluded off.
        toggled = self.run_cli("migrate", "--resume", "--lore", LORE_CLI, "--all-branches", "--exclude-tags", "--exclude-notes", "--exclude-signatures", "--exclude-other-refs")
        self.assertEqual(toggled.returncode, 1)
        self.assertIn("differs from plan.json", toggled.stderr)

        # Negative test 1: extra unmanifested file inside objects/ fails verification.
        extra = archive / "objects" / "extra.raw"
        extra.write_bytes(b"rogue")
        bad_extra = self.run_cli("verify", "--lore", LORE_CLI, *flags)
        self.assertEqual(bad_extra.returncode, 1)
        self.assertTrue(any("Unexpected extra file" in err for err in json.loads(bad_extra.stdout)["errors"]))
        extra.unlink()

        # Negative test 2: corrupting one byte in raw signed commit fails verification.
        raw_path = archive / "objects" / f"{signed}.raw"
        orig_raw = raw_path.read_bytes()
        raw_path.write_bytes(orig_raw[:-1] + bytes([orig_raw[-1] ^ 1]))
        bad_raw = self.run_cli("verify", "--lore", LORE_CLI, *flags)
        self.assertEqual(bad_raw.returncode, 1)
        self.assertTrue(any(signed in err for err in json.loads(bad_raw.stdout)["errors"]))
        raw_path.write_bytes(orig_raw)

        # Negative test 3: corrupting bundle fails verification.
        bundle_path = archive / "excluded-refs.bundle"
        orig_bundle = bundle_path.read_bytes()
        bundle_path.write_bytes(orig_bundle[:-1] + bytes([orig_bundle[-1] ^ 1]))
        bad_bundle = self.run_cli("verify", "--lore", LORE_CLI, *flags)
        self.assertEqual(bad_bundle.returncode, 1)
        self.assertTrue(any("bundle" in err for err in json.loads(bad_bundle.stdout)["errors"]))
        bundle_path.write_bytes(orig_bundle)

        # Negative test 4: removing manifest.json fails verification.
        manifest_path = archive / "manifest.json"
        orig_manifest = manifest_path.read_bytes()
        manifest_path.unlink()
        bad_manifest = self.run_cli("verify", "--lore", LORE_CLI, *flags)
        self.assertEqual(bad_manifest.returncode, 1)
        self.assertTrue(any("manifest.json" in err for err in json.loads(bad_manifest.stdout)["errors"]))
        manifest_path.write_bytes(orig_manifest)

    def test_archive_excluded_creates_no_empty_dir_when_nothing_excluded(self):
        out = self.workspace / "clean_out"
        migrated = self.run_cli("migrate", "--archive-excluded", output=out)
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        self.assertNotIn("excluded_archive", json.loads(migrated.stdout))
        self.assertFalse((out / "excluded-archive").exists())
        verified = self.run_cli("verify", "--lore", LORE_CLI, "--archive-excluded", output=out)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        self.assertEqual(json.loads(verified.stdout)["status"], "pass")
