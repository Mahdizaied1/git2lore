"""Exercise successful readback and real checks against a mismatched Lore store."""

import argparse
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from git_fixture import commit_ids, directory_fingerprint, read_snapshot, revision_metadata
from lore_writer import write_revisions

EXPERIMENTS = Path(__file__).resolve().parent


class PhaseZeroTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = TemporaryDirectory(prefix="git2lore-test-")
        cls.addClassCleanup(temporary.cleanup)
        cls.workspace = Path(temporary.name)
        cls.good = cls.workspace / "good"
        subprocess.run(
            [sys.executable, "-B", str(EXPERIMENTS / "migrate_fixture.py"), "--output", str(cls.good)],
            check=True, capture_output=True, timeout=90,
        )

    def readback(self, run, expected_status):
        report_path = self.workspace / f"{run.name}-verification.json"
        result = subprocess.run(
            [sys.executable, "-B", str(EXPERIMENTS / "verify_fixture.py"), "--lore", str(self.cli),
             "--run", str(run), "--report", str(report_path)],
            capture_output=True, encoding="utf-8", timeout=90,
        )
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(result.returncode, expected_status, (result.stdout, result.stderr, report.get("errors")))
        self.assertTrue(report["git_source_unchanged"])
        self.assertTrue(report["git_source_matches_migration"])
        self.assertTrue(report["original_lore_unchanged"])
        self.assertEqual(len(report["revisions"]), 3)
        return report

    def test_matches_all_revisions(self):
        report = self.readback(self.good, 0)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["mapping_matches_history"])
        first, second, third = report["revisions"]
        self.assertNotIn("assets/café.txt", first["files"])
        self.assertIn("assets/café.txt", second["files"])
        self.assertIn("remove.txt", second["files"])
        self.assertNotIn("remove.txt", third["files"])
        self.assertNotEqual(first["files"]["assets/data.bin"]["lore_sha256"], second["files"]["assets/data.bin"]["lore_sha256"])
        for revision in report["revisions"]:
            self.assertEqual(len(revision["metadata"]), 8)
            self.assertTrue(all(metadata["matches"] for metadata in revision["metadata"].values()))

    def test_flags_changed_bytes_metadata_and_mapping(self):
        run = self.workspace / "mismatch"
        run.mkdir()
        source = run / "git"
        shutil.copytree(self.good / "git", source)
        commits = commit_ids(source)
        revisions = [(read_snapshot(source, commit), revision_metadata(source, commit)) for commit in commits]
        bad_snapshot, bad_metadata = revisions[1]
        bad_snapshot[PurePosixPath("assets/data.bin")] = b"wrong committed bytes"
        bad_metadata["message"] = "wrong message\n"
        hashes = write_revisions(run / "lore", revisions)
        manifest = {
            "git_source_sha256": directory_fingerprint(source),
            "revisions": [
                {"git": commit, "lore": revision} for commit, revision in zip(commits, hashes, strict=True)
            ],
        }
        manifest["revisions"][1]["lore"] = hashes[0]
        (run / "mapping.json").write_text(json.dumps(manifest), encoding="utf-8")

        report = self.readback(run, 1)
        self.assertEqual(report["status"], "fail")
        self.assertFalse(report["mapping_matches_history"])
        second = report["revisions"][1]
        self.assertFalse(second["metadata"]["message"]["matches"])
        self.assertFalse(second["files"]["assets/data.bin"]["matches"])
        self.assertCountEqual(report["errors"], [
            "Git-to-Lore mapping differs from independently discovered history",
            "Revision 2: metadata differs for message",
            "Revision 2: file bytes, kind or mode differ for assets/data.bin",
        ])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lore", required=True, type=Path, help="Path to the matching standalone Lore CLI")
    PhaseZeroTest.cli = parser.parse_args().lore.resolve(strict=True)
    unittest.main(argv=[sys.argv[0]], verbosity=2)
