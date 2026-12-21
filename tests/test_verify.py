"""Exercise independent Git blob reads without requiring Lore."""

import hashlib
import unittest
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiments.phase0.git_fixture import create_git_fixture, git

verifier = import_module("git2lore.verify")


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
