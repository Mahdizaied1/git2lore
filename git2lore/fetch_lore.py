"""Download the pinned Lore CLI or server binary and verify its SHA-256 checksum."""

import argparse
import hashlib
import platform
import shutil
import tarfile
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from .preflight import PreflightError

VERSION = "v0.16.0"
RELEASE = f"https://github.com/EpicGames/lore/releases/download/{VERSION}"
ASSETS = {
    ("Windows", "x86_64"): (
        "x86_64-pc-windows-msvc.zip",
        "ec89e5a9112924f9c0c0add8b68f7121b6d093e6fbe30d778b8ab145b7664324",
    ),
    ("Linux", "x86_64"): (
        "x86_64-unknown-linux-gnu.tar.gz",
        "f07340b06324b583e130280a0da0f7e3c3d78ed1b48c944ab10d28b52274eb04",
    ),
    ("Darwin", "arm64"): (
        "aarch64-apple-darwin.tar.gz",
        "16cca3833f52fc224d62751e8170676dada90ecc0d04ade1a6e7037a7b49fe50",
    ),
}

SERVER_ASSETS = {
    ("Windows", "x86_64"): (
        "x86_64-pc-windows-msvc.zip",
        "6ab4957f13da874688d4355e9e54c1fb56a4ee67798a4accd55d115a9006720e",
    ),
    ("Linux", "x86_64"): (
        "x86_64-unknown-linux-gnu.tar.gz",
        "326f2044480736b72ad3381e6fce20c806684c6726aeb94635e5565edda1a0a4",
    ),
    ("Darwin", "arm64"): (
        "aarch64-apple-darwin.tar.gz",
        "d1b34e49ed2e888c38aae05e5e8bb8139525ecf2682195aed9a57041a66bf0ce",
    ),
}


def extract_binary(archive: Path, output: Path, binary: str) -> None:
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


def fetch_lore(
    output: Path,
    *,
    server: bool = False,
    system: str | None = None,
    machine: str | None = None,
    opener=urllib.request.urlopen,
) -> Path:
    """Download the pinned Lore binary into a new path after verifying SHA-256."""
    output = Path(output)
    if output.is_symlink() or output.is_junction() or output.exists():
        raise PreflightError(f"Output path already exists: {output}")
    if not output.parent.exists():
        raise PreflightError(f"Output parent directory does not exist: {output.parent}")

    system = platform.system() if system is None else system
    raw_machine = platform.machine() if machine is None else machine
    norm_machine = raw_machine.lower().replace("amd64", "x86_64")
    assets = SERVER_ASSETS if server else ASSETS
    if (system, norm_machine) not in assets:
        kind = "Lore server" if server else "Lore CLI"
        raise PreflightError(f"No pinned {kind} asset is configured for {system} {norm_machine}")

    suffix, expected = assets[system, norm_machine]
    prefix = "loreserver" if server else "lore"
    filename = f"{prefix}-{VERSION}-{suffix}"
    binary = f"{prefix}.exe" if system == "Windows" else prefix
    with TemporaryDirectory(prefix="git2lore-cli-") as temporary:
        archive = Path(temporary) / filename
        with opener(f"{RELEASE}/{filename}", timeout=60) as response, archive.open("wb") as payload:
            shutil.copyfileobj(response, payload)
        with archive.open("rb") as payload:
            actual = hashlib.file_digest(payload, "sha256").hexdigest()
            if actual != expected:
                raise RuntimeError(f"Checksum mismatch for {filename}: expected {expected}, got {actual}")
        extract_binary(archive, output, binary)
    return output.resolve()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="New path for the Lore executable")
    parser.add_argument("--server", action="store_true", help="Download the pinned loreserver binary instead of the CLI")
    args = parser.parse_args(argv)
    print(fetch_lore(args.output, server=args.server))


if __name__ == "__main__":
    main()
