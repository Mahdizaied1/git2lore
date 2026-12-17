"""Expose the shared adapter to the original stand-alone experiment scripts."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from git2lore.lore_cli import LORE_BUILD, cli_events, event_data, require_cli_version
