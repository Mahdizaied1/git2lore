"""Download the pinned Lore CLI or server binary (delegates to git2lore.fetch_lore)."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from git2lore.fetch_lore import ASSETS, RELEASE, SERVER_ASSETS, VERSION, extract_binary, fetch_lore, main

__all__ = ["ASSETS", "RELEASE", "SERVER_ASSETS", "VERSION", "extract_binary", "fetch_lore", "main"]

if __name__ == "__main__":
    main()
