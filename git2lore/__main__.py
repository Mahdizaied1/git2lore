"""Command-line entry point for git2lore."""

import argparse
import json
import subprocess
import sys
from pathlib import Path

from .migrate import migrate
from .preflight import PreflightError, preflight
from .verify import verify


def main():
    parser = argparse.ArgumentParser(prog="git2lore", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("preflight", help="Inspect the selected Git graph and tree entries")
    writer = commands.add_parser("migrate", help="Write a selected linear history to a new offline Lore repository")
    reader = commands.add_parser("verify", help="Compare a migrated repository with its Git source")
    for tool in (check, writer, reader):
        tool.add_argument("--source", type=Path, required=True, help="Root of a Git repository")
        tool.add_argument("--tip", required=True, help="Git ref or commit to inspect")
    writer.add_argument("--output", type=Path, required=True, help="New migration output directory")
    writer.add_argument("--resume", action="store_true", help="Verify and resume an existing migration")
    writer.add_argument("--lore", type=Path, help="Path to the standalone Lore CLI when resuming")
    reader.add_argument("--output", type=Path, required=True, help="Directory produced by migrate")
    reader.add_argument("--lore", type=Path, required=True, help="Path to the pinned standalone Lore CLI")
    for tool in (writer, reader):
        tool.add_argument("--all-branches", action="store_true", help="Include all local Git branch tips and their ancestors")
    args = parser.parse_args()

    try:
        if args.command == "migrate":
            plan = migrate(args.source, args.tip, args.output, all_branches=args.all_branches,
                           resume=args.resume, cli=args.lore)
        elif args.command == "verify":
            plan = verify(args.source.resolve(), args.tip, args.output.resolve(), args.lore.resolve(),
                          all_branches=args.all_branches)
        else:
            plan = preflight(args.source, args.tip)
    except (PreflightError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"git2lore: {error}", file=sys.stderr)
        return 1

    print(json.dumps(plan, indent=2))
    return int(plan.get("status") == "fail")


if __name__ == "__main__":
    raise SystemExit(main())
