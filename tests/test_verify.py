"""Exercise independent Git blob reads without requiring Lore."""

import hashlib
import unittest
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiments.phase0.git_fixture import create_git_fixture, git

verifier = import_module("git2lore.verify")
migrator = import_module("git2lore.migrate")
git_source = import_module("git2lore.git_source")


class GitDigestTest(unittest.TestCase):
    def test_batches_and_streams_git_objects_and_interprets_lfs_pointers(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "git"
            create_git_fixture(source)
            lfs_data = b"payload outside Git"
            lfs_digest = hashlib.sha256(lfs_data)
            pointer = (
                f"version https://git-lfs.github.com/spec/v1\n"
                f"oid sha256:{lfs_digest.hexdigest()}\nsize {len(lfs_data)}\n"
            ).encode("ascii")
            payloads = [b"", b"\xff", b"\x00\xff\n" * 400_000, pointer, b"tail"]
            objects = [git(source, "hash-object", "-w", "--stdin", payload=data).decode("ascii").strip()
                       for data in payloads]
            pointers = {}
            with (patch.object(verifier, "BLOB_BATCH_BYTES", 1024),
                  patch.object(verifier, "read_git", wraps=verifier.read_git) as commands):
                observed = dict(verifier.source_digests(source, objects, pointers))

            self.assertEqual(commands.call_count, 3)
            for invocation in commands.call_args_list:
                self.assertEqual(invocation.args[1:], ("cat-file", "--batch"))
            payloads[3] = lfs_data
            self.assertEqual(observed, {oid: (hashlib.sha256(data).digest(), len(data))
                                        for oid, data in zip(objects, payloads, strict=True)})
            self.assertEqual(pointers[objects[3]].sha256, lfs_digest.hexdigest())

    def test_prefetch_small_blobs_batches_and_excludes_empty_large_and_lfs(self):
        with TemporaryDirectory() as directory:
            source = Path(directory) / "git"
            create_git_fixture(source)
            small_a = b"alpha" * 20
            small_b = b"beta" * 20
            small_c = b"gamma" * 20
            empty = b""
            oids = [git(source, "hash-object", "-w", "--stdin", payload=data).decode("ascii").strip()
                    for data in (small_a, small_b, small_c, empty)]
            checked = git_source.CheckedBlobs(
                sizes={oids[0]: len(small_a), oids[1]: len(small_b), oids[2]: len(small_c), oids[3]: 0},
                pointers={oids[2]: object()},
            )
            with (patch.object(migrator, "PREFETCH_BATCH_BYTES", 120),
                  patch.object(migrator, "read_git", wraps=migrator.read_git) as commands):
                prefetched = migrator.prefetch_small_blobs(source, [*oids, oids[0]], checked)
            self.assertEqual(commands.call_count, 2)
            self.assertEqual(prefetched, {oids[0]: small_a, oids[1]: small_b})

    def test_discover_revisions_reports_advanced_branch_and_unexpected_git_commit(self):
        rev_migrated = "a" * 64
        rev_native = "b" * 64
        rev_div = "c" * 64
        git_known = "1" * 40
        git_other = "2" * 40

        def fake_cli(cli, repo, *cmd, **kwargs):
            target = cmd[-1]
            if target == rev_native:
                return [
                    {"tagName": "revisionInfo", "data": {"revision": rev_native, "parent": [rev_migrated, "0" * 64]}},
                ]
            if target == rev_div:
                return [
                    {"tagName": "revisionInfo", "data": {"revision": rev_div, "parent": ["0" * 64, "0" * 64]}},
                    {"tagName": "metadata", "data": {"key": "git-commit", "value": {"tagName": "string", "data": git_other}}},
                ]
            raise AssertionError(target)

        with patch.object(verifier, "cli_events", side_effect=fake_cli):
            with self.assertRaisesRegex(
                ValueError,
                r"Remote Lore branch 'main' has advanced past the migrated revision aaaaaaaaaaaa",
            ):
                verifier.discover_revisions(
                    Path("lore"), Path("repo"), {git_known}, [rev_native],
                    branch_tips={"main": rev_native},
                    manifest_tips={"main": rev_migrated},
                    target_label="Remote Lore",
                )
            with self.assertRaisesRegex(
                ValueError,
                r"Remote Lore branch 'main' diverged to unexpected Git commit 222222222222",
            ):
                verifier.discover_revisions(
                    Path("lore"), Path("repo"), {git_known}, [rev_div],
                    branch_tips={"main": rev_div},
                    manifest_tips={"main": rev_migrated},
                    target_label="Remote Lore",
                )
