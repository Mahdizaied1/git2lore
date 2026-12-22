# Starfield Dodger — Reproducible `git2lore` Demo

This self-contained, offline demonstration lets you try `git2lore` end to end without needing your own game repository, Lore repository, or Lore server.

`Starfield Dodger` is an original, copyright-free Python demo game using only the Python standard library. It ships zero third-party game assets: PNG sprites, thruster audio WAV, and two local Git LFS v1 payloads are generated procedurally on the fly.

## What the demo proves

1. **Fresh install from a release wheel** inside an isolated Python 3.12 virtual environment.
2. **Real Lore CLI download** using `git2lore fetch-lore` with pinned SHA-256 verification (no pre-installed Lore required).
3. **Realistic Git history** with three synthetic contributors, branches (`main`, `feature/audio`, `release/v0.2`), a two-parent merge, edits, deletions, an executable script (`tools/build_check.sh`, `100755`), a case-only rename (`assets/Ship.png` → `assets/ship.png`), binary PNG/WAV assets, two local Git LFS assets, and an annotated tag (`v0.2.0`).
4. **Explicit preflight refusal and guidance** for the non-native Git tag (`v0.2.0`) and merge-generated `ORIG_HEAD`, followed by `--exclude-tags --exclude-other-refs`.
5. **Offline migration with lossless sidecar archive** (`--archive-excluded`) preserving `v0.2.0` separately under `excluded-archive/` while keeping native Lore history clean.
6. **Independent verification** via `git2lore verify` confirming every revision, parent chain, branch tip, path, byte, mode, LFS payload, metadata entry, and sidecar digest.
7. **Source immutability** proved by comparing a full SHA-256 fingerprint of the Git repository before and after migration.
8. **Continued native Lore development**: copies the verified Lore store, checks out `main`, runs the migrated game self-test, applies a genuine new gameplay feature (`v0.3.0` energy shields), re-runs the self-test, and commits it using native `lore stage` and `lore commit`.

## Run it yourself

Download the wheel from GitHub Releases, or build one locally from a checkout first with `python -m build --wheel`.

### Windows (PowerShell)

```powershell
.\demo\run_demo.ps1 -WheelPath .\dist\git2lore-0.1.0a1-py3-none-any.whl
```

### Ubuntu / Linux (Bash)

```bash
chmod +x ./demo/run_demo.sh
./demo/run_demo.sh --wheel ./dist/git2lore-0.1.0a1-py3-none-any.whl
```

### Play the game interactively

To launch the playable `tkinter` window before or after migration (Left/Right arrows to dodge, Space to activate shields in `v0.3.0`):

```text
python <DEMO_WORKDIR>/starfield-lore-work/src/game.py
```

## Preserved evidence

Real captured outputs from running this exact demo against the `0.1.0a1` release wheel live in [`demo/evidence/`](evidence/):

- [`windows-demo-transcript.txt`](evidence/windows-demo-transcript.txt) — sanitized Windows PowerShell run
- [`ubuntu-demo-transcript.txt`](evidence/ubuntu-demo-transcript.txt) — sanitized Ubuntu 24.04 Bash run
- [`verify-report.json`](evidence/verify-report.json) — actual JSON report produced by `git2lore verify`
- [`starfield_demo.gif`](evidence/starfield_demo.gif) — compact animated capture built directly from the real demo outputs and `Starfield Dodger` gameplay simulation
