"""Regression tests for interrupted stores, thin clones, and remote crash detection."""

import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from experiments.phase0.git_fixture import commit, create_git_fixture
from git2lore.preflight import PreflightError
from git2lore.recovery import recover
from git2lore.remote import resolve_remote_auth
from git2lore.verify import verify

ROOT = Path(__file__).resolve().parents[1]
LORE_CLI = os.environ.get("GIT2LORE_LORE_CLI")
LORE_SERVER = os.environ.get("GIT2LORE_LORE_SERVER")
SDK_AVAILABLE = importlib.util.find_spec("lore") is not None


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _start_server(base_dir, flush_delay=1):
    for _ in range(5):
        rpc_port, http_port = _free_port(), _free_port()
        cfg_dir = base_dir / "config"
        store_dir = base_dir / "store"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        store_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "local.toml").write_text(
            f"""[server.quic]
host = "127.0.0.1"
port = {rpc_port}
[server.grpc]
host = "127.0.0.1"
port = {rpc_port}
[server.http]
host = "127.0.0.1"
port = {http_port}
health_only = true
[immutable_store.local]
path = "{store_dir.as_posix()}"
flush_delay_seconds = {flush_delay}
[mutable_store.local]
path = "{store_dir.as_posix()}"
flush_delay_seconds = {flush_delay}
[lock_store.local]
path = "{store_dir.as_posix()}"
""",
            encoding="utf-8",
        )
        log_fh = (base_dir / "server.log").open("ab")
        proc = subprocess.Popen(
            [LORE_SERVER, "--config", str(cfg_dir), "--env", "local"],
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
        )
        deadline = time.monotonic() + 20
        bound = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", rpc_port), timeout=0.3):
                    bound = True
                    break
            except OSError:
                time.sleep(0.1)
        if bound:
            return proc, log_fh, rpc_port
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        log_fh.close()
    raise RuntimeError("Could not start disposable loreserver after 5 port attempts")


def _stop_server(proc, log_fh, hard=False):
    if proc is not None and proc.poll() is None:
        if hard:
            proc.kill()
        else:
            proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    if log_fh is not None:
        log_fh.close()


class ReliabilityUnitTest(unittest.TestCase):
    def test_verify_returns_structured_failure_on_runtime_error_and_redacts_secrets(self):
        with TemporaryDirectory(prefix="git2lore-rel-unit-") as directory:
            root = Path(directory)
            source = root / "src"
            output = root / "out"
            create_git_fixture(source)
            (output / "lore" / ".lore").mkdir(parents=True)
            (output / "mapping.json").write_text(json.dumps({"format": 1, "tip": "0" * 40, "revisions": []}), encoding="utf-8")
            with (
                patch("git2lore.verify.require_cli_version"),
                patch("git2lore.verify.inspect_lore_state", side_effect=RuntimeError("level header file is 0 bytes")),
            ):
                report = verify(source, "main", output, Path("lore"))
            self.assertEqual(report["status"], "fail")
            self.assertTrue(any("0 bytes" in err for err in report["errors"]))

            with (
                patch("git2lore.verify.require_cli_version"),
                patch("git2lore.verify.inspect_lore_state", side_effect=RuntimeError("corrupt graph store")),
            ):
                graph_report = verify(source, "main", output, Path("lore"), all_branches=True)
            self.assertEqual(graph_report["status"], "fail")
            self.assertTrue(any("corrupt graph store" in err for err in graph_report["errors"]))

            tok = root / "tok.txt"
            tok.write_text("secret-token-value-123\n", encoding="utf-8")
            auth = resolve_remote_auth("grpcs://127.0.0.1:50051/demo", access_token_file=tok)
            with (
                patch("git2lore.verify.require_cli_version"),
                patch("git2lore.verify.cli_events", side_effect=RuntimeError("boom secret-token-value-123")),
            ):
                remote_report = verify(
                    source, "main", output, Path("lore"),
                    remote_url="grpcs://127.0.0.1:50051/demo", remote_auth=auth, remote_retries=0,
                )
            self.assertEqual(remote_report["status"], "fail")
            joined = " ".join(remote_report["errors"])
            self.assertNotIn("secret-token-value-123", joined)
            self.assertIn("[REDACTED]", joined)

    def test_recover_wraps_unopenable_lore_store_in_actionable_error(self):
        from types import SimpleNamespace

        with TemporaryDirectory(prefix="git2lore-rec-unit-") as directory:
            root = Path(directory)
            (root / "lore" / ".lore").mkdir(parents=True)
            plan = SimpleNamespace(parents={"1" * 40: []})
            with (
                patch("git2lore.recovery.require_cli_version"),
                patch("git2lore.recovery.inspect_lore_state", side_effect=RuntimeError("level header file is 0 bytes")),
            ):
                with self.assertRaisesRegex(PreflightError, r"Do not edit files inside \.lore/ manually"):
                    recover(root / "src", root, Path("lore"), plan)


@unittest.skipUnless(LORE_CLI and SDK_AVAILABLE, "Requires pinned Lore SDK and GIT2LORE_LORE_CLI")
class ReliabilityIntegrationTest(unittest.TestCase):
    def _cli(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, "-B", "-m", "git2lore", *args],
            cwd=ROOT if cwd is None else cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            timeout=120,
        )

    def test_short_level_pending_fails_cleanly_without_mutating_store(self):
        with TemporaryDirectory(prefix="git2lore-187-test-") as directory:
            root = Path(directory)
            source = root / "src"
            output = root / "out"
            create_git_fixture(source)
            self.assertEqual(
                self._cli("migrate", "--source", str(source), "--tip", "main", "--output", str(output)).returncode,
                0,
            )
            groups = list((output / "lore" / ".lore" / "immutable" / "index").iterdir())
            self.assertTrue(groups, "Expected at least one immutable index group")
            marker = groups[0] / "level.pending"
            marker.write_bytes(b"")

            resumed = self._cli(
                "migrate", "--source", str(source), "--tip", "main", "--output", str(output),
                "--resume", "--lore", LORE_CLI,
            )
            self.assertEqual(resumed.returncode, 1)
            self.assertIn("Do not edit files inside .lore/ manually", resumed.stderr)
            self.assertIn("0 bytes", resumed.stderr)
            self.assertTrue(marker.is_file())
            self.assertEqual(marker.stat().st_size, 0)

            verified = self._cli(
                "verify", "--source", str(source), "--tip", "main", "--output", str(output), "--lore", LORE_CLI,
            )
            self.assertEqual(verified.returncode, 1)
            report = json.loads(verified.stdout)
            self.assertEqual(report["status"], "fail")
            self.assertTrue(any("0 bytes" in err for err in report["errors"]))

    def test_abrupt_kill_leaves_no_short_level_pending_and_resumes(self):
        with TemporaryDirectory(prefix="git2lore-kill-test-") as directory:
            root = Path(directory)
            source = root / "src"
            output = root / "out"
            create_git_fixture(source)
            for idx in range(1, 10):
                (source / f"blob_{idx}.bin").write_bytes(os.urandom(512 * 1024))
                stamp = f"2024-04-{idx:02d}T12:00:00+00:00"
                commit(source, ("T", "t@example.invalid"), ("T", "t@example.invalid"), stamp, stamp, f"add blob {idx}\n")

            proc = subprocess.Popen(
                [sys.executable, "-B", "-m", "git2lore", "migrate", "--source", str(source), "--tip", "main", "--output", str(output)],
                cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and proc.poll() is None:
                if (output / "lore" / ".lore").exists():
                    time.sleep(0.05)
                    break
                time.sleep(0.02)
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)

            idx_dir = output / "lore" / ".lore" / "immutable" / "index"
            for marker in idx_dir.glob("*/level.pending") if idx_dir.exists() else ():
                self.assertGreaterEqual(marker.stat().st_size, 16)

            if (output / "plan.json").is_file():
                resumed = self._cli(
                    "migrate", "--source", str(source), "--tip", "main", "--output", str(output),
                    "--resume", "--lore", LORE_CLI,
                )
                if resumed.returncode != 0 and "anchor branch is missing" in resumed.stderr:
                    # Process was terminated mid-repository_create before Lore wrote its anchor branch.
                    # Confirm resume refuses cleanly without mutating .lore/ and verify refuses cleanly too.
                    self.assertEqual(resumed.returncode, 1, resumed.stderr)
                    self.assertIn("Do not edit files inside .lore/ manually", resumed.stderr)
                    verified = self._cli(
                        "verify", "--source", str(source), "--tip", "main", "--output", str(output), "--lore", LORE_CLI,
                    )
                    self.assertEqual(verified.returncode, 1, verified.stdout + verified.stderr)
                    if verified.stdout.strip():
                        self.assertEqual(json.loads(verified.stdout)["status"], "fail")
                    else:
                        self.assertIn("mapping.json", verified.stderr)
                else:
                    self.assertEqual(resumed.returncode, 0, resumed.stderr)
                    verified = self._cli(
                        "verify", "--source", str(source), "--tip", "main", "--output", str(output), "--lore", LORE_CLI,
                    )
                    self.assertEqual(verified.returncode, 0, verified.stdout + verified.stderr)
                    self.assertEqual(json.loads(verified.stdout)["status"], "pass")

    @unittest.skipUnless(LORE_SERVER, "Requires GIT2LORE_LORE_SERVER")
    def test_verify_detects_thin_clone_missing_history_and_lost_remote_repo(self):
        with TemporaryDirectory(prefix="git2lore-251-290-") as directory:
            root = Path(directory)
            source = root / "src"
            out = root / "out"
            create_git_fixture(source)
            srv_dir = root / "srv"
            proc, log_fh, port = _start_server(srv_dir, flush_delay=1)
            url = f"grpc://127.0.0.1:{port}/rel-repo"
            try:
                migrated = self._cli(
                    "migrate", "--source", str(source), "--tip", "main", "--output", str(out),
                    "--lore", LORE_CLI, "--remote-url", url,
                )
                self.assertEqual(migrated.returncode, 0, migrated.stderr)
                time.sleep(1.5)
                thin_clone = root / "thin_clone"
                subprocess.run([LORE_CLI, "--no-pager", "clone", url, str(thin_clone)], check=True, stdin=subprocess.DEVNULL)
            finally:
                _stop_server(proc, log_fh, hard=False)

            # #251: Lore's own offline repository verify passes on the stopped-server thin clone,
            # while git2lore verify must return structured status=fail.
            lore_rv = subprocess.run(
                [LORE_CLI, "--no-pager", "--offline", "repository", "verify"],
                cwd=thin_clone, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            )
            self.assertEqual(lore_rv.returncode, 0)
            clone_out = root / "clone_out"
            clone_out.mkdir()
            shutil.copytree(thin_clone / ".lore", clone_out / "lore" / ".lore")
            shutil.copy(out / "mapping.json", clone_out / "mapping.json")
            verified_thin = self._cli(
                "verify", "--source", str(source), "--tip", "main", "--output", str(clone_out), "--lore", LORE_CLI,
            )
            self.assertEqual(verified_thin.returncode, 1)
            self.assertEqual(json.loads(verified_thin.stdout)["status"], "fail")

            # #290: if a server comes back without the repository, verify --remote-url fails loudly.
            empty_srv = root / "empty_srv"
            proc2, log_fh2, port2 = _start_server(empty_srv, flush_delay=1)
            try:
                missing_url = f"grpc://127.0.0.1:{port2}/rel-repo"
                verified_lost = self._cli(
                    "verify", "--source", str(source), "--tip", "main", "--output", str(out),
                    "--lore", LORE_CLI, "--remote-url", missing_url, "--remote-retries", "0",
                )
                self.assertEqual(verified_lost.returncode, 1)
                self.assertEqual(json.loads(verified_lost.stdout)["status"], "fail")
            finally:
                _stop_server(proc2, log_fh2, hard=False)
