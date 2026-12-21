"""Test remote Lore URL validation and loopback remote migration/verification."""

import base64
import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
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
from git2lore.remote import (
    is_auth_error,
    is_transient_remote_error,
    parse_remote_url,
    redact_secrets,
    resolve_remote_auth,
    retry_remote,
    wait_for_remote_branches,
)

ROOT = Path(__file__).resolve().parents[1]
LORE_CLI = os.environ.get("GIT2LORE_LORE_CLI")
LORE_SERVER = os.environ.get("GIT2LORE_LORE_SERVER")
SDK_AVAILABLE = importlib.util.find_spec("lore") is not None


def _find_openssl():
    found = shutil.which("openssl")
    if found:
        return found
    for candidate in (r"C:\Program Files\Git\usr\bin\openssl.exe", r"C:\Program Files\Git\mingw64\bin\openssl.exe"):
        if Path(candidate).is_file():
            return candidate
    return None


OPENSSL = _find_openssl()


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class RemoteUrlTest(unittest.TestCase):
    def test_accepts_supported_remote_urls(self):
        for scheme in ("lore", "lores", "grpc", "grpcs"):
            server, name, normalized = parse_remote_url(f"{scheme}://127.0.0.1:50051/sample-repo")
            self.assertEqual(server, f"{scheme}://127.0.0.1:50051")
            self.assertEqual(name, "sample-repo")
            self.assertEqual(normalized, f"{scheme}://127.0.0.1:50051/sample-repo")

    def test_rejects_unsafe_or_unsupported_remote_urls(self):
        for bad in (
            "",
            "http://127.0.0.1:50051/repo",
            "https://127.0.0.1:50051/repo",
            "quic://127.0.0.1:50051/repo",
            "quics://127.0.0.1:50051/repo",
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

    def test_resolve_remote_auth_and_secret_redaction(self):
        with self.assertRaises(PreflightError):
            resolve_remote_auth(None, auth_mode="oidc")
        with self.assertRaises(PreflightError):
            resolve_remote_auth(None, ca_cert=Path("ca.pem"))

        with TemporaryDirectory(prefix="git2lore-auth-unit-") as directory:
            root = Path(directory)
            ca = root / "ca.pem"
            ca.write_text("dummy ca", encoding="utf-8")
            tok = root / "access.tok"
            tok.write_text("synthetic-secret-token-xyz\n", encoding="utf-8")
            bad_tok = root / "bad.tok"
            bad_tok.write_text("line1\nline2\n", encoding="utf-8")
            empty_tok = root / "empty.tok"
            empty_tok.write_text("\n", encoding="utf-8")

            # Refuse tokens over plaintext non-loopback schemes.
            for url in ("grpc://example.com:50051/repo", "lore://example.com:50051/repo"):
                with self.assertRaisesRegex(PreflightError, "plaintext"):
                    resolve_remote_auth(url, access_token_file=tok)

            # Allow tokens over TLS non-loopback and loopback plaintext.
            auth_tls = resolve_remote_auth("grpcs://example.com:50051/repo", ca_cert=ca, access_token_file=tok, auth_mode="oidc", identity="ci-bot")
            self.assertEqual(auth_tls.access_token, "synthetic-secret-token-xyz")
            self.assertEqual(auth_tls.auth_mode, "oidc")
            self.assertEqual(auth_tls.identity, "ci-bot")
            self.assertEqual(auth_tls.ca_cert, ca.resolve())
            self.assertIn("[REDACTED]", redact_secrets("failed token synthetic-secret-token-xyz here", auth_tls))
            self.assertNotIn("synthetic-secret-token-xyz", redact_secrets("failed token synthetic-secret-token-xyz here", auth_tls))

            auth_loop = resolve_remote_auth("grpc://127.0.0.1:50051/repo", access_token_file=tok)
            self.assertEqual(auth_loop.access_token, "synthetic-secret-token-xyz")

            for bad_file in (root / "missing.tok", bad_tok, empty_tok):
                with self.assertRaises(PreflightError) as ctx:
                    resolve_remote_auth("grpcs://127.0.0.1:50051/repo", access_token_file=bad_file)
                self.assertNotIn("line1", str(ctx.exception))

            with self.assertRaises(PreflightError):
                resolve_remote_auth("grpcs://127.0.0.1:50051/repo", ca_cert=root / "missing.pem")
            with self.assertRaises(PreflightError):
                resolve_remote_auth("grpcs://127.0.0.1:50051/repo", auth_mode="invalid")

    def test_retry_remote_handles_transient_token_refresh_and_permanent_errors(self):
        self.assertTrue(is_transient_remote_error('{"errorCode":28,"message":"Disconnected from server"}'))
        self.assertTrue(is_transient_remote_error("Connection reset by peer"))
        self.assertFalse(is_transient_remote_error("Remote Lore branch 'main' has a divergent tip"))
        self.assertFalse(is_transient_remote_error("Remote Lore repository already exists"))
        self.assertTrue(is_auth_error("Lore error 17: Not authorized to access repository"))

        calls = []

        def flaky(_auth):
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("Disconnected from server")
            return "ok"

        self.assertEqual(retry_remote(flaky, retries=3, delay=0.001), "ok")
        self.assertEqual(len(calls), 3)

        # Permanent error must not retry.
        perm_calls = []

        def permanent(_auth):
            perm_calls.append(1)
            raise RuntimeError("Lore error 41: The branch's latest revision has moved on")

        with self.assertRaises(RuntimeError):
            retry_remote(permanent, retries=3, delay=0.001)
        self.assertEqual(len(perm_calls), 1)

        # Auth error retries only when token file contents actually changed.
        with TemporaryDirectory(prefix="git2lore-refresh-unit-") as td:
            tok = Path(td) / "tok"
            tok.write_text("expired-tok\n", encoding="utf-8")
            auth = resolve_remote_auth("grpcs://127.0.0.1:50051/repo", access_token_file=tok)
            seen = []

            def needs_fresh(cur):
                seen.append(cur.access_token)
                if cur.access_token == "expired-tok":
                    tok.write_text("fresh-tok\n", encoding="utf-8")
                    raise RuntimeError("Lore error 17: Not authorized")
                return cur.access_token

            self.assertEqual(retry_remote(needs_fresh, auth=auth, retries=2, delay=0.001), "fresh-tok")
            self.assertEqual(seen, ["expired-tok", "fresh-tok"])

            auth_fresh = resolve_remote_auth("grpcs://127.0.0.1:50051/repo", access_token_file=tok)
            same_seen = []

            def unchanged_fail(cur):
                same_seen.append(cur.access_token)
                raise RuntimeError("Lore error 17: Not authorized")

            with self.assertRaises(RuntimeError):
                retry_remote(unchanged_fail, auth=auth_fresh, retries=2, delay=0.001)
            self.assertEqual(len(same_seen), 1)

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
        with patch("git2lore.remote.inspect_remote_branches", side_effect=lambda *_, **__: next(snapshots)), \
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
flush_delay_seconds = 1
[mutable_store.local]
path = "{store_dir.as_posix()}"
flush_delay_seconds = 1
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


@unittest.skipUnless(
    LORE_CLI and LORE_SERVER and SDK_AVAILABLE and OPENSSL,
    "Requires pinned Lore SDK, GIT2LORE_LORE_CLI, GIT2LORE_LORE_SERVER, and OpenSSL",
)
class RemoteTlsAndAuthLoopbackTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temp = TemporaryDirectory(prefix="git2lore-tls-auth-server-")
        cls.addClassCleanup(cls._temp.cleanup)
        root = Path(cls._temp.name)
        ca_key, cls.ca_cert = root / "ca.key", root / "ca.crt"
        srv_key, srv_csr, srv_crt = root / "srv.key", root / "srv.csr", root / "srv.crt"
        ext_cfg = root / "ext.cnf"
        ext_cfg.write_text(
            "[v3_req]\nsubjectAltName=IP:127.0.0.1,DNS:localhost\n"
            "keyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n",
            encoding="utf-8",
        )
        subprocess.run(
            [OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(ca_key),
             "-out", str(cls.ca_cert), "-days", "1", "-subj", "/CN=git2lore-test-ca"],
            check=True, capture_output=True,
        )
        subprocess.run(
            [OPENSSL, "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(srv_key),
             "-out", str(srv_csr), "-subj", "/CN=localhost"],
            check=True, capture_output=True,
        )
        subprocess.run(
            [OPENSSL, "x509", "-req", "-in", str(srv_csr), "-CA", str(cls.ca_cert), "-CAkey", str(ca_key),
             "-CAcreateserial", "-out", str(srv_crt), "-days", "1", "-extfile", str(ext_cfg), "-extensions", "v3_req"],
            check=True, capture_output=True,
        )

        cls._jwt_key = root / "jwt.key"
        subprocess.run(
            [OPENSSL, "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(cls._jwt_key)],
            check=True, capture_output=True,
        )
        mod_hex = subprocess.check_output(
            [OPENSSL, "rsa", "-in", str(cls._jwt_key), "-modulus", "-noout"], text=True
        ).strip().split("=")[1]
        jwks_port = _free_port()
        cls.issuer = f"http://127.0.0.1:{jwks_port}"
        jwks_bytes = json.dumps({"keys": [{
            "kty": "RSA", "use": "sig", "alg": "RS256", "kid": "test-key-1",
            "n": _b64u(bytes.fromhex(mod_hex)), "e": _b64u((65537).to_bytes(3, "big")),
        }]}).encode("utf-8")
        oidc_bytes = json.dumps({"issuer": cls.issuer, "jwks_uri": f"{cls.issuer}/jwks.json"}).encode("utf-8")

        class OidcHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = oidc_bytes if "openid-configuration" in self.path else jwks_bytes
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        cls._httpd = http.server.HTTPServer(("127.0.0.1", jwks_port), OidcHandler)
        threading.Thread(target=cls._httpd.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls._httpd.shutdown)

        now = int(time.time())
        cls.good_token = cls._make_jwt({"iss": cls.issuer, "aud": "lore-test", "sub": "test-user", "iat": now - 10, "exp": now + 3600})
        cls.bad_token = cls._make_jwt({"iss": cls.issuer, "aud": "wrong-aud", "sub": "test-user", "iat": now - 10, "exp": now + 3600})
        cls.good_token_file = root / "good.tok"
        cls.bad_token_file = root / "bad.tok"
        cls.good_token_file.write_text(cls.good_token + "\n", encoding="utf-8")
        cls.bad_token_file.write_text(cls.bad_token + "\n", encoding="utf-8")

        cls.rpc_port = _free_port()
        http_port = _free_port()
        cfg_dir = root / "config"
        store_dir = root / "store"
        cfg_dir.mkdir()
        store_dir.mkdir()
        (cfg_dir / "local.toml").write_text(
            f"""[server.quic]
host = "127.0.0.1"
port = {cls.rpc_port}
[server.quic.certificate]
cert_file = "{srv_crt.as_posix()}"
pkey_file = "{srv_key.as_posix()}"
[server.grpc]
host = "127.0.0.1"
port = {cls.rpc_port}
verify_client_certs = false
[server.grpc.certificate]
cert_file = "{srv_crt.as_posix()}"
pkey_file = "{srv_key.as_posix()}"
[server.http]
host = "127.0.0.1"
port = {http_port}
health_only = true
[server.auth]
jwt_issuer = ["{cls.issuer}"]
jwt_audience = ["lore-test"]
implicit_actions = ["read", "write", "admin"]
baseline_access = "reachable"
[server.auth.oidc]
client_id = "lore-test-client"
[immutable_store.local]
path = "{store_dir.as_posix()}"
flush_delay_seconds = 1
[mutable_store.local]
path = "{store_dir.as_posix()}"
flush_delay_seconds = 1
[lock_store.local]
path = "{store_dir.as_posix()}"
""",
            encoding="utf-8",
        )
        cls._server_log = (root / "server.log").open("wb")
        cls.addClassCleanup(cls._server_log.close)
        cls._server = subprocess.Popen(
            [LORE_SERVER, "--config", str(cfg_dir), "--env", "local"],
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
                detail = (root / "server.log").read_text("utf-8", errors="replace")[-1200:]
                raise RuntimeError(f"TLS/auth loreserver exited early:\n{detail}")
            try:
                with socket.create_connection(("127.0.0.1", cls.rpc_port), timeout=1):
                    return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("TLS/auth loreserver did not accept loopback connections within 30s")

    @classmethod
    def _make_jwt(cls, claims):
        hdr = _b64u(json.dumps({"alg": "RS256", "typ": "JWT", "kid": "test-key-1"}, separators=(",", ":")).encode("utf-8"))
        body = _b64u(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
        sig = subprocess.check_output([OPENSSL, "dgst", "-sha256", "-sign", str(cls._jwt_key)], input=f"{hdr}.{body}".encode("ascii"))
        return f"{hdr}.{body}.{_b64u(sig)}"

    def setUp(self):
        temp = TemporaryDirectory(prefix="git2lore-tls-case-")
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.source = self.workspace / "git"
        self.output = self.workspace / "out"
        create_git_fixture(self.source)

    def _run(self, subcommand, *arguments, env_extra=None, output=None):
        env = dict(os.environ)
        for key in ("SSL_CERT_FILE", "LORE_ACCESS_TOKEN", "LORE_IDENTITY_TOKEN", "LORE_AUTH_MODE"):
            env.pop(key, None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-B", "-m", "git2lore", subcommand, "--source", str(self.source),
             "--tip", "refs/heads/main", "--output", str(output or self.output), "--lore", LORE_CLI, *arguments],
            cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=180,
        )

    def test_tls_and_jwt_auth_end_to_end_and_secret_hygiene(self):
        url_grpc = f"grpcs://127.0.0.1:{self.rpc_port}/tls-grpc-repo"
        url_lore = f"lores://127.0.0.1:{self.rpc_port}/tls-lore-repo"
        before = directory_fingerprint(self.source)

        # 1. Missing CA cert must fail TLS verification before creating output.
        no_ca_out = self.workspace / "no_ca"
        no_ca = self._run("migrate", "--remote-url", url_grpc, "--access-token-file", str(self.good_token_file), output=no_ca_out)
        self.assertEqual(no_ca.returncode, 1)
        self.assertFalse(no_ca_out.exists())
        self.assertNotIn(self.good_token, no_ca.stderr)

        # 2. Valid CA cert without token must fail authentication before creating output.
        no_tok_out = self.workspace / "no_tok"
        no_tok = self._run("migrate", "--remote-url", url_grpc, "--ca-cert", str(self.ca_cert), output=no_tok_out)
        self.assertEqual(no_tok.returncode, 1)
        self.assertIn("Not authenticated", no_tok.stderr)
        self.assertFalse(no_tok_out.exists())

        # 3. Wrong-audience token must fail authorization and never leak token text.
        bad_tok_out = self.workspace / "bad_tok"
        bad_tok = self._run(
            "migrate", "--remote-url", url_grpc, "--ca-cert", str(self.ca_cert),
            "--access-token-file", str(self.bad_token_file), output=bad_tok_out,
        )
        self.assertEqual(bad_tok.returncode, 1)
        self.assertNotIn(self.bad_token, bad_tok.stdout + bad_tok.stderr)
        self.assertFalse(bad_tok_out.exists())

        # 4. Valid CA cert + --access-token-file succeeds over grpcs:// with --progress!
        migrated = self._run(
            "migrate", "--remote-url", url_grpc, "--ca-cert", str(self.ca_cert),
            "--access-token-file", str(self.good_token_file), "--progress",
        )
        self.assertEqual(migrated.returncode, 0, migrated.stderr)
        mapping = json.loads(migrated.stdout)
        self.assertEqual(mapping["remote_url"], url_grpc)
        self.assertIn("[git2lore] preflight:", migrated.stderr)
        self.assertIn("[git2lore] migrate: 3/3 (100%)", migrated.stderr)
        self.assertIn("[git2lore] push:", migrated.stderr)
        self.assertNotIn(self.good_token, migrated.stdout + migrated.stderr)

        # Neither plan.json nor mapping.json may contain tokens or CA/token paths.
        for name in ("plan.json", "mapping.json"):
            content = (self.output / name).read_text(encoding="utf-8")
            self.assertNotIn(self.good_token, content)
            self.assertNotIn(str(self.ca_cert), content)
            self.assertNotIn(str(self.good_token_file), content)

        verified = self._run(
            "verify", "--remote-url", url_grpc, "--ca-cert", str(self.ca_cert),
            "--access-token-file", str(self.good_token_file), "--progress",
        )
        self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
        report = json.loads(verified.stdout)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(len(report["revisions"]), 3)
        self.assertIn("[git2lore] verify: 3/3 (100%)", verified.stderr)
        self.assertNotIn(self.good_token, verified.stdout + verified.stderr)

        # 5. Stale/mismatched remote URL on --resume must fail cleanly without touching the server.
        mismatched_resume = self._run(
            "migrate", "--resume", "--remote-url", url_lore, "--ca-cert", str(self.ca_cert),
            "--access-token-file", str(self.good_token_file),
        )
        self.assertEqual(mismatched_resume.returncode, 1)
        self.assertIn("differs from plan.json", mismatched_resume.stderr)

        # 6. lores:// with env vars (SSL_CERT_FILE + LORE_ACCESS_TOKEN) also works end-to-end.
        out_lore = self.workspace / "out_lore"
        env_auth = {"SSL_CERT_FILE": str(self.ca_cert), "LORE_ACCESS_TOKEN": self.good_token}
        mig_lore = self._run("migrate", "--remote-url", url_lore, env_extra=env_auth, output=out_lore)
        self.assertEqual(mig_lore.returncode, 0, mig_lore.stderr)
        ver_lore = self._run("verify", "--remote-url", url_lore, env_extra=env_auth, output=out_lore)
        self.assertEqual(ver_lore.returncode, 0, ver_lore.stdout + ver_lore.stderr)
        self.assertEqual(json.loads(ver_lore.stdout)["status"], "pass")
        self.assertEqual(directory_fingerprint(self.source), before)


class _FaultProxy:
    """Pure-stdlib loopback TCP proxy for latency and transient unavailability tests."""

    def __init__(self, target_host, target_port, *, latency_s=0.0, refuse_first_n=0):
        self.target_host = target_host
        self.target_port = target_port
        self.latency_s = latency_s
        self.refuse_first_n = refuse_first_n
        self.accepted = 0
        self.refused = 0
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self._sock.listen(32)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _pipe(self, src, dst):
        try:
            while not self._stop.is_set():
                data = src.recv(16384)
                if not data:
                    break
                if self.latency_s > 0:
                    time.sleep(self.latency_s)
                dst.sendall(data)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                s.close()

    def _serve(self):
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            if self.refused < self.refuse_first_n:
                self.refused += 1
                client.close()
                continue
            self.accepted += 1
            try:
                upstream = socket.create_connection((self.target_host, self.target_port), timeout=5)
            except OSError:
                client.close()
                continue
            threading.Thread(target=self._pipe, args=(client, upstream), daemon=True).start()
            threading.Thread(target=self._pipe, args=(upstream, client), daemon=True).start()

    def close(self):
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=3)


@unittest.skipUnless(
    LORE_CLI and LORE_SERVER and SDK_AVAILABLE and OPENSSL,
    "Requires pinned Lore SDK, GIT2LORE_LORE_CLI, GIT2LORE_LORE_SERVER, and OpenSSL",
)
class RemoteRealisticFaultAndAuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._temp = TemporaryDirectory(prefix="git2lore-fault-auth-")
        cls.addClassCleanup(cls._temp.cleanup)
        cls.root = Path(cls._temp.name)
        cls.ca_key, cls.ca_cert = cls.root / "ca.key", cls.root / "ca.crt"
        subprocess.run(
            [OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(cls.ca_key),
             "-out", str(cls.ca_cert), "-days", "2", "-subj", "/CN=git2lore-fault-ca"],
            check=True, capture_output=True,
        )
        cls.jwt_key = cls.root / "jwt.key"
        subprocess.run(
            [OPENSSL, "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048", "-out", str(cls.jwt_key)],
            check=True, capture_output=True,
        )
        mod_hex = subprocess.check_output(
            [OPENSSL, "rsa", "-in", str(cls.jwt_key), "-modulus", "-noout"], text=True
        ).strip().split("=")[1]
        cls.jwks_port = _free_port()
        cls.issuer = f"http://127.0.0.1:{cls.jwks_port}"
        jwks_bytes = json.dumps({"keys": [{
            "kty": "RSA", "use": "sig", "alg": "RS256", "kid": "k1",
            "n": _b64u(bytes.fromhex(mod_hex)), "e": _b64u((65537).to_bytes(3, "big")),
        }]}).encode("utf-8")
        oidc_bytes = json.dumps({
            "issuer": cls.issuer,
            "jwks_uri": f"{cls.issuer}/jwks.json",
            "token_endpoint": f"{cls.issuer}/token",
            "authorization_endpoint": f"{cls.issuer}/auth",
            "device_authorization_endpoint": f"{cls.issuer}/device",
        }).encode("utf-8")

        def make_jwt_local(exp_offset, *, include_domain=True):
            now = int(time.time())
            claims = {"iss": cls.issuer, "aud": "lore-test", "sub": "bot-user", "iat": now - 10, "exp": now + exp_offset}
            if include_domain:
                claims["root_domains"] = ["127.0.0.1"]
            hdr = _b64u(json.dumps({"alg": "RS256", "typ": "JWT", "kid": "k1"}, separators=(",", ":")).encode("utf-8"))
            body = _b64u(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
            sig = subprocess.check_output([OPENSSL, "dgst", "-sha256", "-sign", str(cls.jwt_key)], input=f"{hdr}.{body}".encode("ascii"))
            return f"{hdr}.{body}.{_b64u(sig)}"

        cls._make_jwt = staticmethod(make_jwt_local)

        class OidcHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = oidc_bytes if "openid-configuration" in self.path else jwks_bytes
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                body = json.dumps({
                    "access_token": make_jwt_local(600, include_domain=True),
                    "token_type": "Bearer",
                    "expires_in": 600,
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        cls._httpd = http.server.HTTPServer(("127.0.0.1", cls.jwks_port), OidcHandler)
        threading.Thread(target=cls._httpd.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls._httpd.shutdown)

    def _make_leaf(self, prefix, san, *, expired=False):
        key = self.root / f"{prefix}.key"
        csr = self.root / f"{prefix}.csr"
        crt = self.root / f"{prefix}.crt"
        ext = self.root / f"{prefix}.ext"
        ext.write_text(
            f"[v3]\nsubjectAltName={san}\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n",
            encoding="utf-8",
        )
        subprocess.run([OPENSSL, "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(csr), "-subj", "/CN=test"], check=True, capture_output=True)
        if not expired:
            subprocess.run([OPENSSL, "x509", "-req", "-in", str(csr), "-CA", str(self.ca_cert), "-CAkey", str(self.ca_key),
                            "-CAcreateserial", "-out", str(crt), "-days", "1", "-extfile", str(ext), "-extensions", "v3"], check=True, capture_output=True)
        else:
            ca_dir = self.root / f"cadb-{prefix}"
            (ca_dir / "newcerts").mkdir(parents=True)
            (ca_dir / "index.txt").write_text("", encoding="utf-8")
            (ca_dir / "serial").write_text("01\n", encoding="utf-8")
            cnf = ca_dir / "ca.cnf"
            cnf.write_text(
                f"[ca]\ndefault_ca = CA_default\n[CA_default]\n"
                f"dir = {ca_dir.as_posix()}\ndatabase = {ca_dir.as_posix()}/index.txt\n"
                f"new_certs_dir = {ca_dir.as_posix()}/newcerts\nserial = {ca_dir.as_posix()}/serial\n"
                f"certificate = {self.ca_cert.as_posix()}\nprivate_key = {self.ca_key.as_posix()}\n"
                f"default_md = sha256\npolicy = policy_any\n[policy_any]\ncommonName = supplied\n",
                encoding="utf-8",
            )
            subprocess.run(
                [OPENSSL, "ca", "-batch", "-config", str(cnf), "-in", str(csr), "-out", str(crt),
                 "-startdate", "20200101000000Z", "-enddate", "20200102000000Z", "-extfile", str(ext), "-extensions", "v3"],
                check=True, capture_output=True,
            )
        return key, crt

    def _start_server(self, store_dir, cert_file, key_file, rpc_port=None):
        rpc_port = rpc_port or _free_port()
        http_port = _free_port()
        cfg_dir = store_dir.parent / f"cfg-{rpc_port}-{time.monotonic_ns()}"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "local.toml").write_text(
            f"""[server.quic]
host = "127.0.0.1"
port = {rpc_port}
[server.quic.certificate]
cert_file = "{cert_file.as_posix()}"
pkey_file = "{key_file.as_posix()}"
[server.grpc]
host = "127.0.0.1"
port = {rpc_port}
verify_client_certs = false
[server.grpc.certificate]
cert_file = "{cert_file.as_posix()}"
pkey_file = "{key_file.as_posix()}"
[server.http]
host = "127.0.0.1"
port = {http_port}
health_only = true
[server.auth]
jwt_issuer = ["{self.issuer}"]
jwt_audience = ["lore-test"]
implicit_actions = ["read", "write", "admin"]
baseline_access = "reachable"
[server.auth.oidc]
client_id = "lore-bot"
[immutable_store.local]
path = "{store_dir.as_posix()}"
flush_delay_seconds = 1
[mutable_store.local]
path = "{store_dir.as_posix()}"
flush_delay_seconds = 1
[lock_store.local]
path = "{store_dir.as_posix()}"
""",
            encoding="utf-8",
        )
        log = (cfg_dir / "server.log").open("wb")
        proc = subprocess.Popen([LORE_SERVER, "--config", str(cfg_dir), "--env", "local"], stdout=log, stderr=subprocess.STDOUT)
        deadline = time.time() + 30
        while time.time() < deadline:
            if proc.poll() is not None:
                log.close()
                raise RuntimeError("loreserver exited early: " + (cfg_dir / "server.log").read_text("utf-8", errors="replace")[-1000:])
            try:
                with socket.create_connection(("127.0.0.1", rpc_port), timeout=1):
                    return proc, log, rpc_port
            except OSError:
                time.sleep(0.2)
        proc.terminate()
        log.close()
        raise RuntimeError("loreserver did not start in time")

    def _stop_server(self, proc, log):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        log.close()

    def _run_cli(self, source, output, subcommand, *arguments, env_extra=None):
        env = dict(os.environ)
        for key in ("SSL_CERT_FILE", "LORE_ACCESS_TOKEN", "LORE_IDENTITY_TOKEN", "LORE_AUTH_MODE", "LORE_AUTH_STORE", "LORE_AUTH_PATH"):
            env.pop(key, None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-B", "-m", "git2lore", subcommand, "--source", str(source),
             "--tip", "refs/heads/main", "--output", str(output), "--lore", LORE_CLI, *arguments],
            cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=180,
        )

    def test_hostname_mismatch_and_expired_cert_renewal(self):
        with TemporaryDirectory(prefix="git2lore-cert-case-") as td:
            work = Path(td)
            source = work / "git"
            store = work / "store"
            store.mkdir()
            create_git_fixture(source)
            tok_file = work / "tok"
            tok_file.write_text(self._make_jwt(600) + "\n", encoding="utf-8")

            # 1. Hostname/SAN mismatch must be refused even when CA is trusted.
            bad_k, bad_c = self._make_leaf("wrong-san", "DNS:wrong.example.invalid")
            p1, l1, port1 = self._start_server(store, bad_c, bad_k)
            try:
                out_bad = work / "out-bad-san"
                res = self._run_cli(source, out_bad, "migrate", "--remote-url", f"grpcs://127.0.0.1:{port1}/san-repo",
                                    "--ca-cert", str(self.ca_cert), "--access-token-file", str(tok_file))
                self.assertEqual(res.returncode, 1)
                self.assertFalse(out_bad.exists())
            finally:
                self._stop_server(p1, l1)

            # 2. Expired TLS leaf cert must be refused; renewing with same CA succeeds.
            exp_k, exp_c = self._make_leaf("expired", "IP:127.0.0.1,DNS:localhost", expired=True)
            p2, l2, port2 = self._start_server(store, exp_c, exp_k)
            try:
                out_exp = work / "out-exp-cert"
                res_exp = self._run_cli(source, out_exp, "migrate", "--remote-url", f"grpcs://127.0.0.1:{port2}/exp-repo",
                                        "--ca-cert", str(self.ca_cert), "--access-token-file", str(tok_file))
                self.assertEqual(res_exp.returncode, 1)
                self.assertFalse(out_exp.exists())
            finally:
                self._stop_server(p2, l2)

            ok_k, ok_c = self._make_leaf("renewed", "IP:127.0.0.1,DNS:localhost")
            p3, l3, port3 = self._start_server(store, ok_c, ok_k, rpc_port=port2)
            try:
                out_ok = work / "out-renewed"
                url = f"grpcs://127.0.0.1:{port3}/renewed-repo"
                mg = self._run_cli(source, out_ok, "migrate", "--remote-url", url, "--ca-cert", str(self.ca_cert), "--access-token-file", str(tok_file))
                self.assertEqual(mg.returncode, 0, mg.stderr)
                vr = self._run_cli(source, out_ok, "verify", "--remote-url", url, "--ca-cert", str(self.ca_cert), "--access-token-file", str(tok_file))
                self.assertEqual(vr.returncode, 0, vr.stdout + vr.stderr)
                self.assertEqual(json.loads(vr.stdout)["status"], "pass")
            finally:
                self._stop_server(p3, l3)

    def test_expired_jwt_and_oidc_store_and_fault_proxy_restart_recovery(self):
        with TemporaryDirectory(prefix="git2lore-fault-case-") as td:
            work = Path(td)
            source = work / "git"
            store = work / "store"
            store.mkdir()
            create_git_fixture(source)
            ok_k, ok_c = self._make_leaf("fault-ok", "IP:127.0.0.1,DNS:localhost")
            proc, log, rpc_port = self._start_server(store, ok_c, ok_k)
            proxy = _FaultProxy("127.0.0.1", rpc_port, latency_s=0.015, refuse_first_n=2)
            try:
                # 1. Expired JWT fails before output without leaking token.
                exp_tok = self._make_jwt(-300)
                exp_file = work / "exp.tok"
                exp_file.write_text(exp_tok + "\n", encoding="utf-8")
                out_exp = work / "out-exp-jwt"
                res_exp = self._run_cli(source, out_exp, "migrate", "--remote-url", f"grpcs://127.0.0.1:{rpc_port}/exp-jwt",
                                        "--ca-cert", str(self.ca_cert), "--access-token-file", str(exp_file), "--remote-retries", "0")
                self.assertEqual(res_exp.returncode, 1)
                self.assertNotIn(exp_tok, res_exp.stderr)
                self.assertFalse(out_exp.exists())

                # 2. Isolated OIDC client_credentials login (no LORE_ACCESS_TOKEN or --access-token-file!).
                auth_dir = work / "auth-store"
                auth_dir.mkdir()
                oidc_env = {
                    "SSL_CERT_FILE": str(self.ca_cert),
                    "LORE_AUTH_STORE": "fallback",
                    "LORE_AUTH_PATH": str(auth_dir),
                    "LORE_CLIENT_SECRET": "synthetic-oidc-secret",
                }
                login = subprocess.run(
                    [LORE_CLI, "--json", "auth", "login", "--client-id", "lore-bot", "--no-browser", f"grpcs://127.0.0.1:{rpc_port}"],
                    env=dict(os.environ, **oidc_env), capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(login.returncode, 0, login.stdout + login.stderr)

                out_oidc = work / "out-oidc"
                url_oidc = f"grpcs://127.0.0.1:{rpc_port}/oidc-repo"
                mg_oidc = self._run_cli(source, out_oidc, "migrate", "--remote-url", url_oidc, env_extra=oidc_env)
                self.assertEqual(mg_oidc.returncode, 0, mg_oidc.stderr)
                vr_oidc = self._run_cli(source, out_oidc, "verify", "--remote-url", url_oidc, env_extra=oidc_env)
                self.assertEqual(vr_oidc.returncode, 0, vr_oidc.stdout + vr_oidc.stderr)
                self.assertEqual(json.loads(vr_oidc.stdout)["status"], "pass")

                # 3. Transient proxy refusals + latency recover via bounded retries.
                good_tok = work / "good.tok"
                good_tok.write_text(self._make_jwt(600) + "\n", encoding="utf-8")
                out_proxy = work / "out-proxy"
                url_proxy = f"grpcs://127.0.0.1:{proxy.port}/proxy-repo"
                mg_proxy = self._run_cli(
                    source, out_proxy, "migrate", "--remote-url", url_proxy,
                    "--ca-cert", str(self.ca_cert), "--access-token-file", str(good_tok),
                    "--remote-retries", "4", "--remote-retry-delay", "0.2",
                )
                self.assertEqual(mg_proxy.returncode, 0, mg_proxy.stderr)
                self.assertGreaterEqual(proxy.refused, 2)
                vr_proxy = self._run_cli(
                    source, out_proxy, "verify", "--remote-url", url_proxy,
                    "--ca-cert", str(self.ca_cert), "--access-token-file", str(good_tok),
                )
                self.assertEqual(vr_proxy.returncode, 0, vr_proxy.stdout + vr_proxy.stderr)

                # 4. Server restart between interrupted push and --resume preserves everything.
                out_rst = work / "out-restart"
                url_rst = f"grpcs://127.0.0.1:{rpc_port}/restart-repo"
                git(source, "branch", "alias-tip", commit_ids(source)[-1])
                stop_script = """
import os, sys
from pathlib import Path
from git2lore import lore_writer
from git2lore.migrate import migrate
from git2lore.remote import resolve_remote_auth

orig = lore_writer.push_branch
def stop_one(*a, **kw):
    res = orig(*a, **kw)
    os._exit(87)
lore_writer.push_branch = stop_one
auth = resolve_remote_auth(sys.argv[4], ca_cert=Path(sys.argv[5]), access_token_file=Path(sys.argv[6]))
migrate(Path(sys.argv[1]), "main", Path(sys.argv[2]), all_branches=True, cli=Path(sys.argv[3]), remote_url=sys.argv[4], remote_auth=auth)
"""
                stopped = subprocess.run(
                    [sys.executable, "-B", "-c", stop_script, str(source), str(out_rst), LORE_CLI, url_rst, str(self.ca_cert), str(good_tok)],
                    cwd=ROOT, capture_output=True, encoding="utf-8", timeout=90,
                )
                self.assertEqual(stopped.returncode, 87, stopped.stderr)
                # Wait past flush_delay_seconds=1 so the local store index persists before hard terminate.
                time.sleep(1.5)
                self._stop_server(proc, log)
                proc, log, _ = self._start_server(store, ok_c, ok_k, rpc_port=rpc_port)
                resumed = self._run_cli(
                    source, out_rst, "migrate", "--all-branches", "--resume", "--remote-url", url_rst,
                    "--ca-cert", str(self.ca_cert), "--access-token-file", str(good_tok),
                )
                self.assertEqual(resumed.returncode, 0, resumed.stderr)
                ver_rst = self._run_cli(
                    source, out_rst, "verify", "--all-branches", "--remote-url", url_rst,
                    "--ca-cert", str(self.ca_cert), "--access-token-file", str(good_tok),
                )
                self.assertEqual(ver_rst.returncode, 0, ver_rst.stdout + ver_rst.stderr)
                self.assertEqual(json.loads(ver_rst.stdout)["status"], "pass")
            finally:
                proxy.close()
                self._stop_server(proc, log)
