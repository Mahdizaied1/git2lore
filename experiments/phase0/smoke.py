"""Commit one file with Lore 0.16.0 and read it back through the Lore CLI."""

import argparse
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from lore_cli import LORE_BUILD, cli_events, event_data, require_cli_version
from lore_writer import SDK_VERSION, write_revisions

PAYLOAD = b"git2lore smoke\r\n\x00\xff\n"
METADATA = {
    "message": "Local revision API smoke test\n\nSecond paragraph.\n",
    "timestamp": 1704164645000,
    "created-by": "Fixture Author",
    "committed-by": "Fixture Committer",
    "git2lore-smoke": "probe marker",
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lore", required=True, type=Path, help="Path to the matching standalone Lore CLI")
    cli = parser.parse_args().lore.resolve(strict=True)
    require_cli_version(cli)

    with TemporaryDirectory(prefix="git2lore-smoke-") as working:
        repository = Path(working) / "lore"
        snapshot = {PurePosixPath("sample.bin"): PAYLOAD}
        (revision,) = write_revisions(repository, [(snapshot, METADATA)])
        if (repository / "sample.bin").exists():
            raise RuntimeError("The SDK unexpectedly wrote the payload into the working tree")

        events = cli_events(cli, repository, "revision", "info", revision)
        info = event_data(events, "revisionInfo")
        if len(info) != 1 or info[0]["revision"] != revision or info[0]["revisionNumber"] != 1:
            raise RuntimeError(f"Unexpected initial revision: {info}")
        metadata = {entry["key"]: entry["value"] for entry in event_data(events, "metadata")}
        for key, expected in METADATA.items():
            expected_type = "numeric" if isinstance(expected, int) else "string"
            if metadata.get(key) != {"tagName": expected_type, "data": expected}:
                raise RuntimeError(f"Lore CLI read different metadata for {key}: {metadata.get(key)}")

        cli_events(cli, repository, "revision", "sync", revision)
        if (repository / "sample.bin").read_bytes() != PAYLOAD:
            raise RuntimeError("Lore CLI materialized different bytes")
        print(f"PASS: SDK {SDK_VERSION}, Lore {LORE_BUILD}, revision {revision}; bytes and metadata match")


if __name__ == "__main__":
    main()
