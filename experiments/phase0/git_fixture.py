"""Create and inspect the disposable Git repository for the Phase 0 experiment."""

import hashlib
import os
import subprocess
from pathlib import PurePosixPath


def git(repository, *arguments, payload=None, identity=None):
    environment = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    environment.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0")
    environment.update(identity or {})
    return subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-C", str(repository), *arguments],
        input=payload, stdout=subprocess.PIPE, check=True, env=environment, timeout=30,
    ).stdout


def commit(repository, author, committer, author_date, committer_date, message):
    author_name, author_email = author
    committer_name, committer_email = committer
    git(repository, "add", "--all")
    git(
        repository, "-c", "commit.gpgsign=false", "commit", "--quiet", "--cleanup=verbatim", "-F", "-",
        payload=message.encode("utf-8"),
        identity={
            "GIT_AUTHOR_NAME": author_name, "GIT_AUTHOR_EMAIL": author_email, "GIT_AUTHOR_DATE": author_date,
            "GIT_COMMITTER_NAME": committer_name, "GIT_COMMITTER_EMAIL": committer_email,
            "GIT_COMMITTER_DATE": committer_date,
        },
    )


def create_git_fixture(repository):
    repository.mkdir()
    git(repository, "init", "--quiet", "--template=", "--initial-branch=main", "--object-format=sha1")
    (repository / "assets").mkdir()
    (repository / "assets" / "data.bin").write_bytes(b"\x00\xff\r\nfirst\x00")
    (repository / "remove.txt").write_bytes(b"remove in the final commit\n")
    (repository / "stable.txt").write_bytes(b"retained exactly\r\n")
    commit(
        repository, ("Ava Example", "ava@example.invalid"), ("Kim Example", "kim@example.invalid"),
        "2024-01-02T03:04:05+05:30", "2024-01-02T15:14:05-04:00", "Add the initial files\n",
    )

    (repository / "assets" / "data.bin").write_bytes(b"\x00\x01updated\xff\n")
    (repository / "assets" / "café.txt").write_bytes("café\n".encode("utf-8"))
    commit(
        repository, ("René Example", "rene@example.invalid"), ("Jo Example", "jo@example.invalid"),
        "2024-02-03T10:05:06-03:30", "2024-02-04T10:10:09+09:00", "Update café data\n\nPreserve the binary edit.\n",
    )

    (repository / "remove.txt").unlink()
    (repository / "assets" / "café.txt").write_bytes("café final\r\n".encode("utf-8"))
    commit(
        repository, ("Zoe Example", "zoe@example.invalid"), ("Jan Example", "jan@example.invalid"),
        "2024-03-04T05:06:07+00:00", "2024-03-04T08:10:11+02:00", "Remove the obsolete file\n",
    )


def sign_commit(repository, revision, *headers):
    """Store a copy of a commit with extra signature header lines; nothing checks the signature."""
    raw_headers, message = git(repository, "cat-file", "commit", revision).split(b"\n\n", 1)
    signed = raw_headers + b"".join(b"\n" + header.encode("ascii") for header in headers) + b"\n\n" + message
    return git(repository, "hash-object", "-t", "commit", "-w", "--stdin", payload=signed).decode("ascii").strip()


PGP_SIGNATURE = ("gpgsig -----BEGIN PGP SIGNATURE-----", " ", " iQEzBAABCAAdFiEE", " -----END PGP SIGNATURE-----")


def commit_ids(repository):
    return git(repository, "rev-list", "--reverse", "HEAD").decode("ascii").splitlines()


def directory_fingerprint(repository):
    """Cover paths and bytes in a small fixture directory, including its store."""
    digest = hashlib.sha256()
    for path in sorted(repository.rglob("*")):
        relative_path = path.relative_to(repository).as_posix().encode("utf-8")
        digest.update(len(relative_path).to_bytes(8, "big"))
        digest.update(relative_path)
        if path.is_dir():
            digest.update(b"d")
        else:
            digest.update(b"f")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def read_snapshot(repository, revision):
    entries = git(repository, "ls-tree", "-r", "-t", "-z", revision).split(b"\0")
    snapshot = {}
    for entry in entries[:-1]:
        attributes, path = entry.split(b"\t", 1)
        mode, kind, object_id = attributes.split()
        file_path = PurePosixPath(path.decode("utf-8"))
        if (mode, kind) == (b"040000", b"tree"):
            snapshot[file_path] = None
        elif (mode, kind) == (b"100644", b"blob"):
            snapshot[file_path] = git(repository, "cat-file", "blob", object_id.decode("ascii"))
        else:
            raise RuntimeError(f"Unsupported fixture node {file_path}: {mode!r} {kind!r}")
    return snapshot


def revision_metadata(repository, revision):
    raw = git(repository, "cat-file", "commit", revision)
    headers, message = raw.decode("utf-8").split("\n\n", 1)
    fields = dict(line.split(" ", 1) for line in headers.splitlines())
    author, _, _ = fields["author"].rsplit(" ", 2)
    committer, seconds, _ = fields["committer"].rsplit(" ", 2)
    return {
        "message": message,
        "timestamp": int(seconds) * 1000,
        "created-by": author,
        "committed-by": committer,
        "git-commit": revision,
        "git-author": fields["author"],
        "git-committer": fields["committer"],
    }
