"""Commit one file with Lore 0.16.0 and read it back through the Lore CLI."""

import argparse
import json
import subprocess
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from lore import Lore, native
from lore.types import LoreMetadata, LoreRevisionTree
from lore.types.args import (
    LoreBranchInfoArgs,
    LoreGlobalArgs,
    LoreRepositoryCreateArgs,
    LoreRevisionTreeAddArgs,
    LoreRevisionTreeAddEntry,
    LoreRevisionTreeCloseArgs,
    LoreRevisionTreeCommitArgs,
    LoreRevisionTreeLoadArgs,
    LoreRevisionTreeMetadataSetArgs,
    LoreRevisionTreeMetadataSetEntry,
    LoreRevisionTreeResolvePathArgs,
    LoreStorageCloseArgs,
    LoreStorageOpenArgs,
    LoreStoragePutArgs,
    LoreStoragePutItem,
)
from lore.types.enums import LoreEventTag, LoreNodeType

SDK_VERSION = "0.16.0"
LORE_BUILD = "0.16.0+3224"
PAYLOAD = b"git2lore smoke\r\n\x00\xff\n"
MESSAGE = "Local revision API smoke test\n\nSecond paragraph.\n"
TIMESTAMP = 1704164645000
EXPECTED_METADATA = {
    "message": {"tagName": "string", "data": MESSAGE},
    "timestamp": {"tagName": "numeric", "data": TIMESTAMP},
    "created-by": {"tagName": "string", "data": "Fixture Author"},
    "committed-by": {"tagName": "string", "data": "Fixture Committer"},
    "git2lore-smoke": {"tagName": "string", "data": "probe marker"},
}


def one_event(operation, tag):
    events = operation.filter_by_type([tag]).collect()
    if len(events) != 1:
        raise RuntimeError(f"Expected one {tag.name} event, got {len(events)}")
    return events[0]


def cli_events(cli, repository, *command):
    result = subprocess.run(
        [str(cli), "--repository", str(repository), "--offline", "--json", *command],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    if result.returncode:
        raise RuntimeError(f"Lore CLI {command} failed:\n{result.stdout}{result.stderr}")
    events = [json.loads(line) for line in result.stdout.splitlines()]
    completion = [event["data"]["status"] for event in events if event["tagName"] == "complete"]
    if completion != [0]:
        raise RuntimeError(f"Lore CLI {command} reported completion statuses {completion}")
    return events


def require_versions(cli):
    cli_version = subprocess.check_output([str(cli), "--version"], encoding="utf-8", timeout=30).strip()
    observed = version("lore-vcs"), native.lore_version(), cli_version
    if observed != (SDK_VERSION, LORE_BUILD, f"lore {LORE_BUILD}"):
        raise RuntimeError(f"Expected SDK {SDK_VERSION} and native/CLI build {LORE_BUILD}, got {observed}")


def create_revision(repository):
    settings = LoreGlobalArgs(repository_path=str(repository), offline=True, no_gc=True)
    created = one_event(
        Lore.repository_create(settings, LoreRepositoryCreateArgs(repository_url="git2lore-smoke")),
        LoreEventTag.REPOSITORY_CREATE,
    )
    branch = one_event(
        Lore.branch_info(settings, LoreBranchInfoArgs(branch="main")), LoreEventTag.BRANCH_INFO
    )
    store = one_event(
        Lore.storage_open(settings, LoreStorageOpenArgs(repository_path=str(repository))),
        LoreEventTag.STORAGE_OPENED,
    ).handle_id
    try:
        loaded = one_event(
            Lore.revision_tree_load(settings, LoreRevisionTreeLoadArgs(store=store, repository=created.id)),
            LoreEventTag.REVISION_TREE_LOADED,
        )
        tree = LoreRevisionTree(loaded.handle_id)
        try:
            root = one_event(
                Lore.revision_tree_resolve_path(settings, LoreRevisionTreeResolvePathArgs(handle=tree)),
                LoreEventTag.REVISION_TREE_RESOLVE_PATH_COMPLETE,
            ).node_id
            stored = one_event(
                Lore.storage_put(
                    settings,
                    LoreStoragePutArgs(
                        handle=store, items=[LoreStoragePutItem(partition=created.id, data=PAYLOAD)]
                    ),
                ),
                LoreEventTag.STORAGE_PUT_ITEM_COMPLETE,
            )
            if not stored.stored_local:
                raise RuntimeError(f"Lore did not store the smoke payload locally: {stored.error}")
            entry = LoreRevisionTreeAddEntry(
                parent_node_id=root, name="sample.bin", kind=LoreNodeType.FILE,
                mode=0o644, size=len(PAYLOAD), address=stored.address,
            )
            Lore.revision_tree_add(settings, LoreRevisionTreeAddArgs(handle=tree, entries=[entry])).wait()
            entries = [
                LoreRevisionTreeMetadataSetEntry(key="branch", value=LoreMetadata.from_context(branch.id))
            ]
            for key, value in EXPECTED_METADATA.items():
                if value["tagName"] == "numeric":
                    typed_value = LoreMetadata.from_numeric(value["data"])
                else:
                    typed_value = LoreMetadata.from_string(value["data"])
                entries.append(LoreRevisionTreeMetadataSetEntry(key=key, value=typed_value))
            Lore.revision_tree_metadata_set(
                settings, LoreRevisionTreeMetadataSetArgs(handle=tree, entries=entries)
            ).wait()
            committed = one_event(
                Lore.revision_tree_commit(settings, LoreRevisionTreeCommitArgs(handle=tree)),
                LoreEventTag.REVISION_TREE_COMMIT_COMPLETE,
            )
            return committed.revision_hash.hex()
        finally:
            Lore.revision_tree_close(settings, LoreRevisionTreeCloseArgs(handle=tree)).wait()
    finally:
        Lore.storage_close(settings, LoreStorageCloseArgs(handle=store)).wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lore", required=True, type=Path, help="Path to the matching standalone Lore CLI")
    cli = parser.parse_args().lore.resolve(strict=True)
    require_versions(cli)

    with TemporaryDirectory(prefix="git2lore-smoke-") as working:
        repository = Path(working) / "lore"
        repository.mkdir()
        try:
            revision = create_revision(repository)
        finally:
            Lore.shutdown()

        if (repository / "sample.bin").exists():
            raise RuntimeError("The SDK unexpectedly wrote the payload into the working tree")
        events = cli_events(cli, repository, "revision", "info", revision)
        info = [event["data"] for event in events if event["tagName"] == "revisionInfo"]
        if len(info) != 1 or info[0]["revision"] != revision or info[0]["revisionNumber"] != 1:
            raise RuntimeError(f"Unexpected initial revision: {info}")
        metadata = {
            event["data"]["key"]: event["data"]["value"]
            for event in events
            if event["tagName"] == "metadata"
        }
        for key, expected in EXPECTED_METADATA.items():
            if metadata.get(key) != expected:
                raise RuntimeError(f"Lore CLI read different metadata for {key}: {metadata.get(key)}")
        cli_events(cli, repository, "revision", "sync", revision)
        if (repository / "sample.bin").read_bytes() != PAYLOAD:
            raise RuntimeError("Lore CLI materialized different bytes")
        print(f"PASS: SDK {SDK_VERSION}, Lore {LORE_BUILD}, revision {revision}; bytes and metadata match")


if __name__ == "__main__":
    main()
