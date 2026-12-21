"""Read Lore command events from the standalone offline CLI."""

import json
import subprocess

from .process import command_timeout

LORE_BUILD = "0.16.0+3224"


def require_cli_version(cli):
    observed = subprocess.check_output([str(cli), "--version"], encoding="utf-8", timeout=command_timeout.get()).strip()
    if observed != f"lore {LORE_BUILD}":
        raise RuntimeError(f"Expected Lore CLI build {LORE_BUILD}, got {observed}")


def cli_events(cli, repository, *command, offline=True):
    args = [str(cli)]
    if repository is not None:
        args.extend(["--repository", str(repository)])
    if offline:
        args.append("--offline")
    args.extend(["--json", *command])
    result = subprocess.run(
        args,
        cwd=repository if repository is not None else None,
        capture_output=True,
        encoding="utf-8",
        timeout=command_timeout.get(),
    )
    if result.returncode:
        raise RuntimeError(f"Lore CLI {command} failed:\n{result.stdout}{result.stderr}")
    events = [json.loads(line) for line in result.stdout.split("\n") if line]
    completion = event_data(events, "complete")
    if len(completion) != 1 or completion[0]["status"] != 0:
        raise RuntimeError(f"Lore CLI {command} reported completion {completion}")
    return events


def event_data(events, tag):
    return [event["data"] for event in events if event["tagName"] == tag]
