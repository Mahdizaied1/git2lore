"""Command-line entry point for git2lore."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from . import __version__
from .migrate import migrate
from .preflight import PreflightError, preflight
from .process import DEFAULT_TIMEOUT, with_command_timeout
from .verify import verify


def positive_seconds(value):
    try:
        seconds = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("enter a positive whole number of seconds") from error
    if seconds < 1:
        raise argparse.ArgumentTypeError("enter a positive whole number of seconds")
    return seconds


def main():
    parser = argparse.ArgumentParser(prog="git2lore", description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("preflight", help="Inspect the selected Git graph and tree entries")
    writer = commands.add_parser("migrate", help="Write a selected Git history to a new offline Lore repository")
    reader = commands.add_parser("verify", help="Compare a migrated repository with its Git source")
    for tool in (check, writer, reader):
        tool.add_argument("--source", type=Path, required=True, help="Root of a Git repository")
        tool.add_argument("--tip", required=True, help="Git ref or commit to inspect")
        tool.add_argument("--command-timeout", type=positive_seconds, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                          help="Maximum time per Git or Lore CLI invocation (default: %(default)s)")
        tool.add_argument("--all-branches", action="store_true", help="Include all local Git branch tips and their ancestors")
        tool.add_argument("--exclude-tags", action="store_true",
                          help="Migrate without Git tags, which Lore cannot represent, and record them as excluded")
        tool.add_argument("--exclude-notes", action="store_true",
                          help="Migrate without Git notes, which Lore cannot represent, and record them as excluded")
        tool.add_argument("--exclude-signatures", action="store_true",
                          help="Migrate signed commits without their gpgsig headers and record which commits were signed")
        tool.add_argument("--exclude-other-refs", action="store_true",
                          help="Migrate without remotes, the stash and other non-branch refs, and record them as excluded")
    writer.add_argument("--output", type=Path, required=True, help="New migration output directory")
    writer.add_argument("--resume", action="store_true", help="Verify and resume an existing migration")
    writer.add_argument("--lore", type=Path, help="Path to the standalone Lore CLI when resuming or using --remote-url")
    writer.add_argument("--remote-url", help="Lore server repository URL (e.g. grpc://host:port/repo) to publish to")
    reader.add_argument("--output", type=Path, required=True, help="Directory produced by migrate")
    reader.add_argument("--lore", type=Path, required=True, help="Path to the pinned standalone Lore CLI")
    reader.add_argument("--remote-url", help="Lore server repository URL to clone and independently verify")
    args = parser.parse_args()
    exclude = frozenset(
        kind for kind in ("tags", "notes", "signatures", "other-refs")
        if getattr(args, f"exclude_{kind.replace('-', '_')}")
    )

    try:
        with with_command_timeout(args.command_timeout):
            if args.command == "migrate":
                plan = migrate(args.source, args.tip, args.output, all_branches=args.all_branches,
                               resume=args.resume, cli=args.lore, exclude=exclude, remote_url=args.remote_url)
            elif args.command == "verify":
                plan = verify(args.source.resolve(), args.tip, args.output.resolve(), args.lore.resolve(),
                              all_branches=args.all_branches, exclude=exclude, remote_url=args.remote_url)
            else:
                plan = preflight(args.source, args.tip, all_branches=args.all_branches, exclude=exclude)
    except (PreflightError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"git2lore: {error}", file=sys.stderr)
        return 1

    print(json.dumps(plan, indent=2))
    return int(plan.get("status") == "fail")


if __name__ == "__main__":
    raise SystemExit(main())
