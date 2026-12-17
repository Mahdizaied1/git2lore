"""Download the pinned Lore CLI and verify the release asset checksum."""

import argparse
import hashlib
import platform
import shutil
import tarfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

VERSION = "v0.16.0"
RELEASE = f"https://github.com/EpicGames/lore/releases/download/{VERSION}"
ASSETS = {
    ("Windows", "x86_64"): (
        "x86_64-pc-windows-msvc.zip", "ec89e5a9112924f9c0c0add8b68f7121b6d093e6fbe30d778b8ab145b7664324",
    ),
    ("Linux", "x86_64"): (
        "x86_64-unknown-linux-gnu.tar.gz", "f07340b06324b583e130280a0da0f7e3c3d78ed1b48c944ab10d28b52274eb04",
    ),
    ("Darwin", "arm64"): (
        "aarch64-apple-darwin.tar.gz", "16cca3833f52fc224d62751e8170676dada90ecc0d04ade1a6e7037a7b49fe50",
    ),
}


def extract_binary(archive, output, binary):
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as package:
            (member,) = [item for item in package.namelist() if PurePosixPath(item).name == binary]
            with package.open(member) as source, output.open("xb") as destination:
                shutil.copyfileobj(source, destination)
    else:
        with tarfile.open(archive, "r:gz") as package:
            (member,) = [item for item in package if item.isfile() and PurePosixPath(item.name).name == binary]
            with package.extractfile(member) as source, output.open("xb") as destination:
                shutil.copyfileobj(source, destination)
        output.chmod(0o755)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="New path for the Lore executable")
    output = parser.parse_args().output
    system = platform.system()
    machine = platform.machine().lower().replace("amd64", "x86_64")
    if (system, machine) not in ASSETS:
        parser.error(f"No pinned Lore CLI asset is configured for {system} {machine}")
    suffix, expected = ASSETS[system, machine]
    filename = f"lore-{VERSION}-{suffix}"
    with TemporaryDirectory(prefix="git2lore-cli-") as temporary:
        archive = Path(temporary) / filename
        with urllib.request.urlopen(f"{RELEASE}/{filename}", timeout=60) as response, archive.open("wb") as payload:
            shutil.copyfileobj(response, payload)
        with archive.open("rb") as payload:
            if hashlib.file_digest(payload, "sha256").hexdigest() != expected:
                raise RuntimeError(f"Checksum mismatch for {filename}")
        extract_binary(archive, output, "lore.exe" if system == "Windows" else "lore")
    print(output.resolve())


if __name__ == "__main__":
    main()
