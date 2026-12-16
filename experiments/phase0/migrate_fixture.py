"""Generate a three-commit Git fixture and recreate its revisions offline."""

import argparse
import json
from pathlib import Path

from git_fixture import commit_ids, create_git_fixture, directory_fingerprint, read_snapshot, revision_metadata
from lore_writer import write_revisions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="A fresh directory for the generated fixture")
    output = parser.parse_args().output.resolve()
    output.mkdir(exist_ok=False)
    source = output / "git"
    create_git_fixture(source)
    before = directory_fingerprint(source)

    commits = commit_ids(source)
    if len(commits) != 3:
        raise RuntimeError(f"Expected three fixture commits, got {commits}")
    revisions = [(read_snapshot(source, commit), revision_metadata(source, commit)) for commit in commits]
    hashes = write_revisions(output / "lore", revisions)
    if len(set(hashes)) != len(commits):
        raise RuntimeError(f"Expected exactly three distinct Lore revisions, got {hashes}")
    if directory_fingerprint(source) != before:
        raise RuntimeError("The Git fixture changed during the migration")

    manifest = {
        "git_source_sha256": before,
        "revisions": [
            {"git": commit, "lore": revision} for commit, revision in zip(commits, hashes, strict=True)
        ],
    }
    (output / "mapping.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(manifest))


if __name__ == "__main__":
    main()
