"""Command-line entry point for git2lore."""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

from . import __version__
from .fetch_lore import fetch_lore
from .migrate import migrate
from .preflight import PreflightError, preflight
from .process import DEFAULT_TIMEOUT, with_command_timeout
from .remote import DEFAULT_REMOTE_RETRIES, DEFAULT_REMOTE_RETRY_DELAY, redact_secrets, resolve_remote_auth
from .verify import verify


def positive_seconds(value):
    try:
        seconds = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("enter a positive whole number of seconds") from error
    if seconds < 1:
        raise argparse.ArgumentTypeError("enter a positive whole number of seconds")
    return seconds


def non_negative_int(value):
    try:
        parsed = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("enter a non-negative whole number") from error
    if parsed < 0:
        raise argparse.ArgumentTypeError("enter a non-negative whole number")
    return parsed


def positive_float(value):
    try:
        parsed = float(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("enter a positive number of seconds") from error
    if parsed <= 0:
        raise argparse.ArgumentTypeError("enter a positive number of seconds")
    return parsed


class _ProgressReporter:
    """Emit throttled single-line progress updates to stderr (stdout stays pure JSON)."""

    def __init__(self, stream):
        self._stream = stream
        self._last = {}

    def __call__(self, stage, done, total, detail=None):
        now = time.monotonic()
        if detail is not None:
            print(f"[git2lore] {stage}: {detail}", file=self._stream, flush=True)
            return
        last_stage_time = self._last.get(stage, 0.0)
        if done == total or done == 0 or done % 10 == 0 or (now - last_stage_time) >= 1.0:
            self._last[stage] = now
            if total > 0:
                pct = int((done * 100) / total)
                print(f"[git2lore] {stage}: {done}/{total} ({pct}%)", file=self._stream, flush=True)
            else:
                print(f"[git2lore] {stage}: {done}", file=self._stream, flush=True)


def _add_remote_options(parser):
    parser.add_argument(
        "--remote-url",
        help=(
            "Experimental: Lore server repository URL (lore://, lores://, grpc://, or grpcs://) to publish to or verify. "
            "Upstream loreserver 0.16.0 can lose recent acknowledged writes on sudden crash before flush_delay_seconds elapses"
        ),
    )
    parser.add_argument(
        "--ca-cert",
        type=Path,
        help="Path to a PEM CA certificate bundle for verifying TLS server certificates (sets SSL_CERT_FILE)",
    )
    parser.add_argument(
        "--identity",
        help="Lore identity name passed to online CLI and SDK calls (not a secret)",
    )
    parser.add_argument(
        "--auth-mode",
        choices=("auto", "grpc", "oidc"),
        help="Lore authentication mode (defaults to LORE_AUTH_MODE or 'auto')",
    )
    parser.add_argument(
        "--access-token-file",
        type=Path,
        help="Read an access token from a file instead of LORE_ACCESS_TOKEN (tokens are never passed on argv)",
    )
    parser.add_argument(
        "--identity-token-file",
        type=Path,
        help="Read an identity token from a file instead of LORE_IDENTITY_TOKEN (tokens are never passed on argv)",
    )
    parser.add_argument(
        "--remote-retries",
        type=non_negative_int,
        default=DEFAULT_REMOTE_RETRIES,
        metavar="N",
        help="Maximum retries on transient remote transport errors or rotated token files (default: %(default)s)",
    )
    parser.add_argument(
        "--remote-retry-delay",
        type=positive_float,
        default=DEFAULT_REMOTE_RETRY_DELAY,
        metavar="SECONDS",
        help="Initial exponential backoff delay between remote retries (default: %(default)s)",
    )


def main():
    parser = argparse.ArgumentParser(
        prog="git2lore",
        description=__doc__,
        epilog=(
            "Examples:\n"
            "  git2lore fetch-lore --output ./lore\n"
            "  git2lore preflight  --source ./repo --tip main --all-branches\n"
            "  git2lore migrate    --source ./repo --tip main --output ./out --all-branches --archive-excluded --exclude-tags\n"
            "  git2lore verify     --source ./repo --tip main --output ./out --lore ./lore --all-branches --archive-excluded --exclude-tags\n"
            "  git2lore migrate    --source ./repo --tip main --output ./out --all-branches --include-remote origin --exclude-tags\n"
            "  git2lore migrate    --source ./repo --tip main --output ./out --all-branches --resume --lore ./lore\n"
            "  git2lore migrate    --source ./repo --tip main --output ./out --lore ./lore \\\n"
            "                      --remote-url grpcs://host:port/repo --ca-cert ./ca.pem --access-token-file ./tok\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    fetcher = commands.add_parser("fetch-lore", help="Download the pinned standalone Lore CLI or server binary")
    fetcher.add_argument("--output", type=Path, required=True, help="New destination path for the downloaded binary")
    fetcher.add_argument("--server", action="store_true", help="Download the pinned loreserver binary instead of the CLI")
    check = commands.add_parser("preflight", help="Inspect the selected Git graph and tree entries")
    writer = commands.add_parser("migrate", help="Write a selected Git history to a new Lore repository")
    reader = commands.add_parser("verify", help="Compare a migrated repository with its Git source")
    for tool in (check, writer, reader):
        tool.add_argument("--source", type=Path, required=True, help="Root of a Git repository")
        tool.add_argument("--tip", required=True, help="Git ref or commit to inspect")
        tool.add_argument("--command-timeout", type=positive_seconds, default=DEFAULT_TIMEOUT, metavar="SECONDS",
                          help="Maximum time per Git or Lore CLI invocation (default: %(default)s)")
        tool.add_argument("--all-branches", action="store_true", help="Include all local Git branch tips and their ancestors")
        tool.add_argument(
            "--include-remote", metavar="REMOTE",
            help="With --all-branches, also migrate non-divergent remote-tracking branches under refs/remotes/REMOTE/ read-only",
        )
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
    writer.add_argument(
        "--archive-excluded", action="store_true",
        help="Write a separate lossless non-native Git archival sidecar (excluded-archive/) for excluded refs and signed commits",
    )
    _add_remote_options(writer)
    reader.add_argument("--output", type=Path, required=True, help="Directory produced by migrate")
    reader.add_argument("--lore", type=Path, required=True, help="Path to the pinned standalone Lore CLI")
    reader.add_argument(
        "--archive-excluded", action="store_true",
        help="Require excluded-archive/ to exist and verify it (recorded archives are always verified when present in mapping.json)",
    )
    _add_remote_options(reader)
    for tool in (writer, reader):
        verbosity = tool.add_mutually_exclusive_group()
        verbosity.add_argument("--progress", action="store_true", help="Emit progress updates to stderr")
        verbosity.add_argument("--quiet", action="store_true", help="Suppress stderr progress updates")

    args = parser.parse_args()
    exclude = frozenset()
    if args.command != "fetch-lore":
        exclude = frozenset(
            kind for kind in ("tags", "notes", "signatures", "other-refs")
            if getattr(args, f"exclude_{kind.replace('-', '_')}")
        )

    remote_auth = None
    on_progress = None
    try:
        if args.command == "fetch-lore":
            print(fetch_lore(args.output, server=args.server))
            return 0
        if args.command in ("migrate", "verify"):
            remote_auth = resolve_remote_auth(
                args.remote_url,
                ca_cert=args.ca_cert,
                identity=args.identity,
                auth_mode=args.auth_mode,
                access_token_file=args.access_token_file,
                identity_token_file=args.identity_token_file,
            )
            if args.progress or (not args.quiet and sys.stderr.isatty()):
                on_progress = _ProgressReporter(sys.stderr)

        with with_command_timeout(args.command_timeout):
            if args.command == "migrate":
                plan = migrate(
                    args.source, args.tip, args.output, all_branches=args.all_branches,
                    resume=args.resume, cli=args.lore, exclude=exclude,
                    remote_url=args.remote_url, remote_auth=remote_auth, on_progress=on_progress,
                    remote_retries=args.remote_retries, remote_retry_delay=args.remote_retry_delay,
                    archive_excluded=args.archive_excluded, include_remote=args.include_remote,
                )
            elif args.command == "verify":
                plan = verify(
                    args.source.resolve(), args.tip, args.output.resolve(), args.lore.resolve(),
                    all_branches=args.all_branches, exclude=exclude,
                    remote_url=args.remote_url, remote_auth=remote_auth, on_progress=on_progress,
                    remote_retries=args.remote_retries, remote_retry_delay=args.remote_retry_delay,
                    archive_excluded=args.archive_excluded, include_remote=args.include_remote,
                )
            else:
                plan = preflight(
                    args.source, args.tip, all_branches=args.all_branches,
                    exclude=exclude, include_remote=args.include_remote,
                )
    except (PreflightError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"git2lore: {redact_secrets(str(error), remote_auth)}", file=sys.stderr)
        return 1

    print(json.dumps(plan, indent=2))
    return int(plan.get("status") == "fail")


if __name__ == "__main__":
    raise SystemExit(main())
