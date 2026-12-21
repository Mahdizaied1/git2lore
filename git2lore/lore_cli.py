"""Read Lore command events from the standalone CLI."""

import json
import os
import subprocess

from .process import command_timeout

LORE_BUILD = "0.16.0+3224"


def require_cli_version(cli):
    observed = subprocess.check_output([str(cli), "--version"], encoding="utf-8", timeout=command_timeout.get()).strip()
    if observed != f"lore {LORE_BUILD}":
        raise RuntimeError(f"Expected Lore CLI build {LORE_BUILD}, got {observed}")


def cli_events(cli, repository, *command, offline=True, auth=None, fast_local=False):
    args = [str(cli)]
    if repository is not None:
        args.extend(["--repository", str(repository)])
    if offline:
        args.append("--offline")
        if fast_local and repository is not None:
            # Safe only on disposable temporary store copies used for readback.
            args.extend(["--no-gc", "--no-background-flush", "--fast-flush"])
    env = None
    if auth is not None and not offline:
        from .remote import cli_auth_args, cli_auth_env, redact_secrets

        args.extend(cli_auth_args(auth))
        overrides = cli_auth_env(auth)
        if overrides:
            env = dict(os.environ)
            env.update(overrides)
    else:
        redact_secrets = None
    args.extend(["--json", *command])
    result = subprocess.run(
        args,
        cwd=repository if repository is not None else None,
        env=env,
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
