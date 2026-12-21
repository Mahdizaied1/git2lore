"""Test remote Lore URL validation and loopback remote migration/verification."""

import hashlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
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
from git2lore.preflight import PreflightError
from git2lore.remote import parse_remote_url, wait_for_remote_branches

ROOT = Path(__file__).resolve().parents[1]
LORE_CLI = os.environ.get("GIT2LORE_LORE_CLI")
LORE_SERVER = os.environ.get("GIT2LORE_LORE_SERVER")
SDK_AVAILABLE = importlib.util.find_spec("lore") is not None


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RemoteUrlTest(unittest.TestCase):
    def test_accepts_supported_remote_urls(self):
        for scheme in ("grpc", "grpcs", "quic", "quics"):
            server, name, normalized = parse_remote_url(f"{scheme}://127.0.0.1:50051/sample-repo")
            self.assertEqual(server, f"{scheme}://127.0.0.1:50051")
            self.assertEqual(name, "sample-repo")
            self.assertEqual(normalized, f"{scheme}://127.0.0.1:50051/sample-repo")

    def test_rejects_unsafe_or_unsupported_remote_urls(self):
        for bad in (
            "",
            "http://127.0.0.1:50051/repo",
            "https://127.0.0.1:50051/repo",
            "grpc://user:pass@127.0.0.1:50051/repo",
            "grpc://127.0.0.1:50051",
            "grpc://127.0.0.1:50051/",
            "grpc://127.0.0.1:50051/a/b",
            "grpc://127.0.0.1:50051/..",
            "grpc://127.0.0.1:50051/repo?x=1",
            "grpc://127.0.0.1:50051/repo#frag",
            "grpc://127.0.0.1:notaport/repo",
        ):
            with self.subTest(url=bad):
                with self.assertRaises(PreflightError):
                    parse_remote_url(bad)

    def test_migrate_remote_requires_lore_cli(self):
        with TemporaryDirectory(prefix="git2lore-remote-cli-") as directory:
            source = Path(directory) / "git"
            output = Path(directory) / "out"
            create_git_fixture(source)
            result = subprocess.run(
                [sys.executable, "-B", "-m", "git2lore", "migrate", "--source", str(source),
                 "--tip", "main", "--output", str(output), "--remote-url", "grpc://127.0.0.1:50051/demo"],
                cwd=ROOT, capture_output=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("requires --lore", result.stderr)
            self.assertFalse(output.exists())

    def test_wait_for_remote_branches_retries_lag_and_fails_on_divergence(self):
        from unittest.mock import patch

        expected = {"main": "c1", "feat": "c2"}
        hashes = {"c1": "a" * 64, "c2": "b" * 64}
        zero = "0" * 64
        snapshots = iter([
            {"main": {"latest": zero}},
            {"main": {"latest": hashes["c1"]}},
            {"main": {"latest": hashes["c1"]}, "feat": {"latest": hashes["c2"]}},
        ])
        with patch("git2lore.remote.inspect_remote_branches", side_effect=lambda *_: next(snapshots)), \
             patch("git2lore.remote.time.sleep"):
            wait_for_remote_branches(None, None, expected, hashes, timeout=5.0, interval=0.0)

        divergent = {"main": {"latest": "d" * 64}}
        with patch("git2lore.remote.inspect_remote_branches", return_value=divergent):
            with self.assertRaises(PreflightError):
                wait_for_remote_branches(None, None, expected, hashes, timeout=5.0, interval=0.0)


@unittest.skipUnless(
    LORE_CLI and LORE_SERVER and SDK_AVAILABLE,
    "Requires pinned Lore SDK, GIT2LORE_LORE_CLI and GIT2LORE_LORE_SERVER",
)
class RemoteLoopbackMigrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._server_temp = TemporaryDirectory(prefix="git2lore-loopback-server-")
        cls.addClassCleanup(cls._server_temp.cleanup)
        root = Path(cls._server_temp.name)
        config_dir = root / "config"
        store_dir = root / "server-store"
        config_dir.mkdir()
        store_dir.mkdir()
        cls.rpc_port = _free_port()
        cls.http_port = _free_port()
        (config_dir / "local.toml").write_text(
            f"""[server.quic]
host = "127.0.0.1"
port = {cls.rpc_port}
[server.grpc]
host = "127.0.0.1"
port = {cls.rpc_port}
[server.http]
host = "127.0.0.1"
port = {cls.http_port}
health_only = true
[immutable_store.local]
path = "{store_dir.as_posix()}"
[mutable_store.local]
path = "{store_dir.as_posix()}"
[lock_store.local]
path = "{store_dir.as_posix()}"
""",
            encoding="utf-8",
        )
        cls._server_log = (root / "server.log").open("wb")
        cls.addClassCleanup(cls._server_log.close)
        cls._server = subprocess.Popen(
            [LORE_SERVER, "--config", str(config_dir), "--env", "local"],
            stdout=cls._server_log, stderr=subprocess.STDOUT,
        )

        def stop_server():
            if cls._server.poll() is None:
                cls._server.terminate()
                try:
                    cls._server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    cls._server.kill()
                    cls._server.wait(timeout=10)

        cls.addClassCleanup(stop_server)
        deadline = time.time() + 30
        while time.time() < deadline:
            if cls._server.poll() is not None:
                cls._server_log.flush()
                detail = (root / "server.log").read_text("utf-8", errors="replace")[-1000:]
                raise RuntimeError(f"loreserver exited early:\n{detail}")
            try:
                with socket.create_connection(("127.0.0.1", cls.rpc_port), timeout=1):
                    cls.server_url = f"grpc://127.0.0.1:{cls.rpc_port}"
                    return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("loreserver did not accept loopback connections within 30s")

    def setUp(self):
        temp = TemporaryDirectory(prefix="git2lore-remote-test-")
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.source = self.workspace / "git"
        self.output = self.workspace / "out"
        create_git_fixture(self.source)

    def repo_url(self, name):
        return f"{self.server_url}/{name}-{self.id().rsplit('.', 1)[-1].replace('_', '-')}"

    def command(self, subcommand, *arguments, source=None, output=None):
        return subprocess.run(
            [sys.executable, "-B", "-m", "git2lore", subcommand, "--source", str(source or self.source),
             "--tip", "refs/heads/main", "--output", str(output or self.output), "--lore", LORE_CLI, *arguments],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=180,
        )

    def commit_change(self, message):
        identity = ("Remote Test", "remote@example.invalid")
        timestamp = "2024-06-01T12:00:00+00:00"
        commit(self.source, identity, identity, timestamp, timestamp, message + "\n")

    def test_linear_remote_migration_and_independent_clone_verification(self):
        url = self.repo_url("lin")
        before = directory_fingerprint(self.source)

        migrated = self.command("migrate", "--remote-url", url)
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        mapping = json.loads(migrated.stdout)
        self.assertEqual(mapping["remote_url"], url)
        out_before = directory_fingerprint(self.output)

        verified = self.command("verify", "--remote-url", url)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        report = json.loads(verified.stdout)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["remote_url"], url)
        self.assertEqual(len(report["revisions"]), 3)
        self.assertEqual(directory_fingerprint(self.source), before)
        self.assertEqual(directory_fingerprint(self.output), out_before)

        offline_verify = self.command("verify")
        self.assertEqual(offline_verify.returncode, 1)
        self.assertIn("Mapping differs", json.loads(offline_verify.stdout)["errors"][0])

    def test_all_branches_remote_preserves_merges_aliases_modes_renames_lfs_and_exclusions(self):
        url = self.repo_url("full")
        base = commit_ids(self.source)[-1]

        # Executable file + case-only rename + file<->dir replacement + LFS payload
        (self.source / "tool.sh").write_bytes(b"#!/bin/sh\necho ok\n")
        git(self.source, "add", "tool.sh")
        git(self.source, "update-index", "--chmod=+x", "tool.sh")
        (self.source / "node").write_bytes(b"plain file\n")
        git(self.source, "add", "node")
        self.commit_change("Add executable and node file")
        with_exec = commit_ids(self.source)[-1]

        # Feature branch: add LFS payload + case-only rename on tool.sh
        git(self.source, "checkout", "-q", "-b", "feature/assets", with_exec)
        lfs_bytes = bytes(range(256)) * 64
        digest = hashlib.sha256(lfs_bytes).hexdigest()
        (self.source / "asset.bin").write_text(
            f"version https://git-lfs.github.com/spec/v1\noid sha256:{digest}\nsize {len(lfs_bytes)}\n",
            encoding="ascii", newline="\n",
        )
        cache = self.source / ".git" / "lfs" / "objects" / digest[:2] / digest[2:4] / digest
        cache.parent.mkdir(parents=True)
        cache.write_bytes(lfs_bytes)
        (self.source / "node").unlink()
        (self.source / "node").mkdir()
        (self.source / "node" / "child.txt").write_bytes(b"replaced dir\n")
        self.commit_change("Feature with LFS and dir replacement")
        feat_tip = commit_ids(self.source)[-1]
        git(self.source, "branch", "alias-feat", feat_tip)

        # Deleted merged side branch
        git(self.source, "checkout", "-q", "-b", "temp-side", base)
        (self.source / "side.txt").write_bytes(b"deleted branch data\x00\xff")
        self.commit_change("Deleted side branch")
        side_tip = commit_ids(self.source)[-1]
        git(self.source, "checkout", "-q", "main")
        git(self.source, "branch", "-D", "temp-side")

        # Case-only rename on main + empty file
        (self.source / "stable.txt").rename(self.source / "Stable.tmp")
        (self.source / "Stable.tmp").rename(self.source / "Stable.txt")
        (self.source / "empty.bin").write_bytes(b"")
        self.commit_change("Case rename and empty file")
        main_renamed = commit_ids(self.source)[-1]

        # Signed merge 1 (main + feature/assets)
        git(self.source, "read-tree", "--reset", "-u", feat_tip)
        stable_bytes = (self.source / "stable.txt").read_bytes()
        (self.source / "stable.txt").unlink()
        (self.source / "Stable.txt").write_bytes(stable_bytes)
        (self.source / "empty.bin").write_bytes(b"")
        git(self.source, "add", "--all")
        tree_m1 = git(self.source, "write-tree").decode("ascii").strip()
        identity = {
            "GIT_AUTHOR_NAME": "Merger", "GIT_AUTHOR_EMAIL": "m@example.invalid",
            "GIT_COMMITTER_NAME": "Merger", "GIT_COMMITTER_EMAIL": "m@example.invalid",
            "GIT_AUTHOR_DATE": "2024-06-02T00:00:00Z", "GIT_COMMITTER_DATE": "2024-06-02T00:00:00Z",
        }
        m1 = git(self.source, "commit-tree", tree_m1, "-p", main_renamed, "-p", feat_tip, "-m", "Merge feature",
                 identity=identity).decode("ascii").strip()
        m1 = sign_commit(self.source, m1, *PGP_SIGNATURE)
        # Merge 2 (m1 + deleted side_tip)
        (self.source / "side.txt").write_bytes(b"deleted branch data\x00\xff")
        git(self.source, "add", "side.txt")
        tree_m2 = git(self.source, "write-tree").decode("ascii").strip()
        m2 = git(self.source, "commit-tree", tree_m2, "-p", m1, "-p", side_tip, "-m", "Merge deleted side",
                 identity=identity).decode("ascii").strip()
        git(self.source, "update-ref", "refs/heads/main", m2)
        git(self.source, "read-tree", "--reset", "-u", m2)
        git(self.source, "tag", "v1.0", m2)
        before = directory_fingerprint(self.source)

        opts = ("--all-branches", "--exclude-tags", "--exclude-signatures", "--remote-url", url)
        migrated = self.command("migrate", *opts)
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        mapping = json.loads(migrated.stdout)
        self.assertEqual(mapping["branches"]["feature/assets"], mapping["branches"]["alias-feat"])
        self.assertEqual(mapping["excluded_signatures"], [m1])
        self.assertIn("refs/tags/v1.0", mapping["excluded_refs"])
        self.assertTrue(any(e["git"] == side_tip and e["branch"].startswith("git2lore-") for e in mapping["revisions"]))
        self.assertEqual(directory_fingerprint(self.source), before)

        # Delete the local LFS payload before verifying remotely from the server!
        cache.unlink()
        verified = self.command("verify", *opts)
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        report = json.loads(verified.stdout)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["lfs_objects_checked"], 1)
        self.assertEqual(report["excluded_signatures"], 1)
        self.assertEqual(report["excluded_refs"], 1)
        self.assertEqual(len(report["revisions"]), 9)

    def test_interrupted_remote_push_and_local_write_resume_cleanly(self):
        # Case A: interrupt after pushing first branch (main), then resume!
        url_a = self.repo_url("resume-push")
        base = commit_ids(self.source)[-1]
        git(self.source, "branch", "alias-tip", base)
        interrupt_push = """
import os, sys
from pathlib import Path
from git2lore import lore_writer
from git2lore.migrate import migrate

orig = lore_writer.push_branch
def stop_after_one(*args, **kwargs):
    res = orig(*args, **kwargs)
    os._exit(85)

lore_writer.push_branch = stop_after_one
migrate(Path(sys.argv[1]), "main", Path(sys.argv[2]), all_branches=True, cli=Path(sys.argv[3]), remote_url=sys.argv[4])
"""
        stopped = subprocess.run(
            [sys.executable, "-B", "-c", interrupt_push, str(self.source), str(self.output), LORE_CLI, url_a],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=90,
        )
        self.assertEqual(stopped.returncode, 85, stopped.stderr)
        self.assertTrue((self.output / "plan.json").is_file())
        self.assertFalse((self.output / "mapping.json").exists())

        resumed = self.command("migrate", "--all-branches", "--resume", "--remote-url", url_a)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        ver = self.command("verify", "--all-branches", "--remote-url", url_a)
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertEqual(json.loads(ver.stdout)["status"], "pass")

        # Idempotent second resume
        again = self.command("migrate", "--all-branches", "--resume", "--remote-url", url_a)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout), json.loads(resumed.stdout))

        # Case B: interrupt mid-local-write (after first flush, before any remote push), then resume!
        url_b = self.repo_url("resume-local")
        out_b = self.workspace / "out_b"
        interrupt_local = """
import os, sys
from pathlib import Path
from git2lore import lore_writer
from git2lore.migrate import migrate

orig = lore_writer.flush_store
def stop_first(*args, **kwargs):
    orig(*args, **kwargs)
    os._exit(86)

lore_writer.flush_store = stop_first
migrate(Path(sys.argv[1]), "main", Path(sys.argv[2]), all_branches=True, cli=Path(sys.argv[3]), remote_url=sys.argv[4])
"""
        stopped_b = subprocess.run(
            [sys.executable, "-B", "-c", interrupt_local, str(self.source), str(out_b), LORE_CLI, url_b],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=90,
        )
        self.assertEqual(stopped_b.returncode, 86, stopped_b.stderr)
        resumed_b = self.command("migrate", "--all-branches", "--resume", "--remote-url", url_b, output=out_b)
        self.assertEqual(resumed_b.returncode, 0, resumed_b.stderr)
        ver_b = self.command("verify", "--all-branches", "--remote-url", url_b, output=out_b)
        self.assertEqual(ver_b.returncode, 0, ver_b.stdout + ver_b.stderr)

    def test_refuses_existing_remote_repository_and_divergent_remote_branch(self):
        url = self.repo_url("conflict")
        first = self.command("migrate", "--remote-url", url)
        self.assertEqual(first.returncode, 0, first.stderr)

        # Fresh migrate targeting same existing remote URL must fail before creating output!
        second_out = self.workspace / "second_out"
        second = self.command("migrate", "--remote-url", url, output=second_out)
        self.assertEqual(second.returncode, 1)
        self.assertIn("already exists", second.stderr)
        self.assertFalse(second_out.exists())

        # Original remote repo remains intact and verifiable!
        ver_orig = self.command("verify", "--remote-url", url)
        self.assertEqual(ver_orig.returncode, 0, ver_orig.stdout + ver_orig.stderr)

        # Divergent remote branch refuses overwrite on resume
        url_div = self.repo_url("divergent")
        out_div = self.workspace / "out_div"
        interrupt_local = """
import os, sys
from pathlib import Path
from git2lore import lore_writer
from git2lore.migrate import migrate

orig = lore_writer.flush_store
def stop_first(*args, **kwargs):
    orig(*args, **kwargs)
    os._exit(86)

lore_writer.flush_store = stop_first
migrate(Path(sys.argv[1]), "main", Path(sys.argv[2]), cli=Path(sys.argv[3]), remote_url=sys.argv[4])
"""
        stopped = subprocess.run(
            [sys.executable, "-B", "-c", interrupt_local, str(self.source), str(out_div), LORE_CLI, url_div],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=90,
        )
        self.assertEqual(stopped.returncode, 86, stopped.stderr)

        # Clone from server in a separate dir and push a divergent commit to main!
        push_div = """
import sys
from pathlib import Path
from types import SimpleNamespace
from lore import Lore
from lore.types import LoreStorageRemoteConfig
from lore.types.args import LoreBranchInfoArgs, LoreGlobalArgs, LoreRepositoryCloneArgs, LoreStorageCloseArgs, LoreStorageOpenArgs
from lore.types.enums import LoreEventTag
from git2lore.lore_writer import commit_tree, load_tree, one_event, push_branch

clone_dir = Path(sys.argv[1])
url, server_url = sys.argv[2], sys.argv[3]
settings = LoreGlobalArgs(repository_path=str(clone_dir), offline=False, no_gc=True, sync_data=True)
try:
    cloned = one_event(Lore.repository_clone(settings, LoreRepositoryCloneArgs(repository_url=url)), LoreEventTag.REPOSITORY_CLONE_END)
    # Query repo id & main branch id
    info = one_event(Lore.branch_info(settings, LoreBranchInfoArgs(branch="main")), LoreEventTag.BRANCH_INFO)
    from git2lore.lore_cli import cli_events, event_data
    st = cli_events(Path(sys.argv[4]), clone_dir, "repository", "status", offline=False)
    repo_id = bytes.fromhex(event_data(st, "repositoryStatusRevision")[0]["repository"])
    store = one_event(Lore.storage_open(settings, LoreStorageOpenArgs(
        repository_path=str(clone_dir), remote_config=LoreStorageRemoteConfig(remote_url=server_url), has_remote_config=True
    )), LoreEventTag.STORAGE_OPENED).handle_id
    try:
        with load_tree(settings, store, SimpleNamespace(id=repo_id), b"") as t:
            commit_tree(settings, t, {"message": "Other client commit\\n", "timestamp": 1704067200000}, info.id)
        push_branch(settings, store, repo_id, info.id)
    finally:
        Lore.storage_close(settings, LoreStorageCloseArgs(handle=store)).wait()
finally:
    Lore.shutdown()
"""
        clone_div = self.workspace / "clone_div"
        clone_div.mkdir()
        div_res = subprocess.run(
            [sys.executable, "-B", "-c", push_div, str(clone_div), url_div, self.server_url, LORE_CLI],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(div_res.returncode, 0, div_res.stderr)

        refused = self.command("migrate", "--resume", "--remote-url", url_div, output=out_div)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("divergent tip", refused.stderr)

        # Adding a rogue branch on the remote fails verify --remote-url
        url_clone = self.workspace / "clone_url"
        subprocess.run([LORE_CLI, "--json", "clone", url, str(url_clone)], check=True, capture_output=True, timeout=30)
        subprocess.run([LORE_CLI, "--repository", str(url_clone), "--json", "revision", "sync", "main@LATEST"],
                       check=True, capture_output=True, timeout=30)
        subprocess.run([LORE_CLI, "--repository", str(url_clone), "--json", "branch", "create", "rogue-remote"],
                       check=True, capture_output=True, timeout=30)
        subprocess.run([LORE_CLI, "--repository", str(url_clone), "--json", "push"],
                       check=True, capture_output=True, timeout=30)
        bad_ver = self.command("verify", "--remote-url", url)
        self.assertEqual(bad_ver.returncode, 1)
        self.assertIn("branch names differ", json.loads(bad_ver.stdout)["errors"][0])
