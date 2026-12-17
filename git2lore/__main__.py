"""Command-line entry point for git2lore."""

import argparse
import json
import sys
from pathlib import Path

from .preflight import PreflightError, preflight


def main():
    parser = argparse.ArgumentParser(prog="git2lore", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("preflight", help="Inspect the selected Git history without modifying it")
    check.add_argument("--source", type=Path, required=True, help="Root of a Git repository")
    check.add_argument("--tip", required=True, help="Git ref or commit to inspect")
    args = parser.parse_args()

    try:
        plan = preflight(args.source, args.tip)
    except PreflightError as error:
        print(f"git2lore: {error}", file=sys.stderr)
        return 1

    print(json.dumps(plan, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
