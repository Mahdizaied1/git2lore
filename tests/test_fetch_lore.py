"""Exercise the built-in pinned Lore fetcher without network access."""

import hashlib
import io
import os
import subprocess
import sys
import tarfile
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from git2lore import fetch_lore as fetcher
from git2lore.preflight import PreflightError

REPOSITORY = Path(__file__).resolve().parents[1]


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class FetchLoreTest(unittest.TestCase):
    def test_extracts_verified_zip_and_tar_archives(self):
        with TemporaryDirectory(prefix="git2lore-fetch-") as td:
            root = Path(td)
            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w") as zf:
                zf.writestr("nested/lore.exe", b"win-cli-bytes")
            zip_bytes = zip_buf.getvalue()
            zip_sha = hashlib.sha256(zip_bytes).hexdigest()

            out_win = root / "lore.exe"
            with patch.dict(fetcher.ASSETS, {("Windows", "x86_64"): ("test.zip", zip_sha)}):
                result = fetcher.fetch_lore(
                    out_win, system="Windows", machine="AMD64",
                    opener=lambda url, timeout=60: _FakeResponse(zip_bytes),
                )
            self.assertEqual(result, out_win.resolve())
            self.assertEqual(out_win.read_bytes(), b"win-cli-bytes")

            tar_buf = io.BytesIO()
            with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
                payload = b"linux-srv-bytes"
                info = tarfile.TarInfo("dir/loreserver")
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            tar_bytes = tar_buf.getvalue()
            tar_sha = hashlib.sha256(tar_bytes).hexdigest()

            out_lin = root / "loreserver"
            with patch.dict(fetcher.SERVER_ASSETS, {("Linux", "x86_64"): ("test.tar.gz", tar_sha)}):
                result = fetcher.fetch_lore(
                    out_lin, server=True, system="Linux", machine="x86_64",
                    opener=lambda url, timeout=60: _FakeResponse(tar_bytes),
                )
            self.assertEqual(result, out_lin.resolve())
            self.assertEqual(out_lin.read_bytes(), b"linux-srv-bytes")
            if os.name != "nt":
                self.assertTrue(out_lin.stat().st_mode & 0o111)

    def test_refuses_checksum_mismatch_existing_output_and_unknown_platform(self):
        with TemporaryDirectory(prefix="git2lore-fetch-") as td:
            root = Path(td)
            existing = root / "lore.exe"
            existing.write_bytes(b"keep-me")
            with self.assertRaisesRegex(PreflightError, "already exists"):
                fetcher.fetch_lore(existing, system="Windows", machine="AMD64")
            self.assertEqual(existing.read_bytes(), b"keep-me")

            missing_parent = root / "missing" / "lore.exe"
            with self.assertRaisesRegex(PreflightError, "parent directory"):
                fetcher.fetch_lore(missing_parent, system="Windows", machine="AMD64")

            with self.assertRaisesRegex(PreflightError, "No pinned Lore CLI"):
                fetcher.fetch_lore(root / "out", system="FreeBSD", machine="riscv64")

            bad_out = root / "bad-lore.exe"
            with patch.dict(fetcher.ASSETS, {("Windows", "x86_64"): ("test.zip", "0" * 64)}):
                with self.assertRaisesRegex(RuntimeError, "Checksum mismatch"):
                    fetcher.fetch_lore(
                        bad_out, system="Windows", machine="AMD64",
                        opener=lambda url, timeout=60: _FakeResponse(b"corrupt"),
                    )
            self.assertFalse(bad_out.exists())

    def test_cli_fetch_lore_help(self):
        res = subprocess.run(
            [sys.executable, "-B", "-m", "git2lore", "fetch-lore", "--help"],
            cwd=REPOSITORY, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("--output", res.stdout)
        self.assertIn("--server", res.stdout)
