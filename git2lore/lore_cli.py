"""Read Lore command events from the standalone CLI, with optional ephemeral service reuse."""

import json
import os
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from .process import command_timeout

LORE_BUILD = "0.16.0+3224"


def require_cli_version(cli):
    observed = subprocess.check_output([str(cli), "--version"], encoding="utf-8", timeout=command_timeout.get()).strip()
    if observed != f"lore {LORE_BUILD}":
        raise RuntimeError(f"Expected Lore CLI build {LORE_BUILD}, got {observed}")


@contextmanager
def lore_service_session(cli, *, enabled=True, startup_timeout=5.0):
    """Run an isolated ephemeral `lore service` for local offline verification batches.

    Falls back gracefully to per-command execution if startup does not succeed.
    Always stops and reaps the service process on exit.
    """
    if not enabled:
        yield None
        return

    with TemporaryDirectory(prefix="git2lore-svc-") as scratch:
        sock_path = Path(scratch) / "lore-service.sock"
        service_env = {"LORE_SERVICE_SOCKET": str(sock_path), "LORE_USE_SERVICE": "1"}
        proc_env = dict(os.environ)
        proc_env.update(service_env)
        proc = None
        try:
            proc = subprocess.Popen(
                [str(cli), "service", "run"],
                env=proc_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            deadline = time.monotonic() + startup_timeout
            ready = False
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    status = subprocess.run(
                        [str(cli), "--json", "service", "status"],
                        env=proc_env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        encoding="utf-8",
                        timeout=min(5.0, command_timeout.get()),
                    )
                    if status.returncode == 0:
                        events = [json.loads(line) for line in status.stdout.split("\n") if line]
                        statuses = event_data(events, "serviceStatus")
                        if statuses and statuses[0].get("running") == 1:
                            ready = True
                            break
                except (OSError, ValueError, subprocess.SubprocessError):
                    pass
                time.sleep(0.1)
            if not ready:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                proc = None
                yield None
                return
            yield service_env
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    subprocess.run(
                        [str(cli), "service", "stop"],
                        env=proc_env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=5,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)


def cli_events(cli, repository, *command, offline=True, auth=None, fast_local=False, service_env=None):
    args = [str(cli)]
    if repository is not None:
        args.extend(["--repository", str(repository)])
    if offline:
        args.append("--offline")
        if fast_local and repository is not None:
            # Safe only on disposable temporary store copies used for readback.
            args.extend(["--no-gc", "--no-background-flush", "--fast-flush"])
    env = None
    if service_env and offline:
        env = dict(os.environ)
        env.update(service_env)
    if auth is not None and not offline:
        from .remote import cli_auth_args, cli_auth_env, redact_secrets

        args.extend(cli_auth_args(auth))
        overrides = cli_auth_env(auth)
        if overrides:
            env = dict(env or os.environ)
            env.update(overrides)
    else:
        redact_secrets = None
    args.extend(["--json", *command])
    result = subprocess.run(
        args,
        cwd=repository if repository is not None else None,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=command_timeout.get(),
    )
    if result.returncode:
        detail = f"{result.stdout}{result.stderr}"
        if redact_secrets is not None:
            detail = redact_secrets(detail, auth)
        raise RuntimeError(f"Lore CLI {command} failed:\n{detail}")
    events = [json.loads(line) for line in result.stdout.split("\n") if line]
    completion = event_data(events, "complete")
    if len(completion) != 1 or completion[0]["status"] != 0:
        detail = str(completion)
        if redact_secrets is not None:
            detail = redact_secrets(detail, auth)
        raise RuntimeError(f"Lore CLI {command} reported completion {detail}")
    return events


def event_data(events, tag):
    return [event["data"] for event in events if event["tagName"] == tag]
