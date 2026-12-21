#!/usr/bin/env python3
"""Generate the self-contained, copyright-free Starfield Dodger Git demo repository."""

from __future__ import annotations

import argparse
import hashlib
import math
import os
import random
import struct
import subprocess
import zlib
from pathlib import Path

GAME_V1 = '''#!/usr/bin/env python3
"""Starfield Dodger - original copyright-free demo game for git2lore."""

from __future__ import annotations

import argparse
import random
import sys
from dataclasses import dataclass, field

VERSION = "0.1.0"
WIDTH = 480
HEIGHT = 320
PLAYER_SPEED = 18


@dataclass
class Asteroid:
    x: int
    y: int
    vy: int
    radius: int = 12


@dataclass
class GameState:
    player_x: int = WIDTH // 2
    player_y: int = HEIGHT - 36
    score: int = 0
    lives: int = 3
    ticks: int = 0
    alive: bool = True
    audio_enabled: bool = False
    shield_charges: int = 0
    shield_active: bool = False
    asteroids: list[Asteroid] = field(default_factory=list)
    rng_seed: int = 42

    def __post_init__(self) -> None:
        self._rng = random.Random(self.rng_seed)

    def move(self, dx: int) -> None:
        self.player_x = max(24, min(WIDTH - 24, self.player_x + dx))

    def activate_shield(self) -> bool:
        if self.shield_charges > 0 and not self.shield_active:
            self.shield_charges -= 1
            self.shield_active = True
            return True
        return False

    def step(self, force_spawn: bool = False) -> None:
        if not self.alive:
            return
        self.ticks += 1
        if force_spawn or self.ticks % 4 == 1:
            self.asteroids.append(Asteroid(x=self._rng.randint(24, WIDTH - 24), y=0, vy=18))
        remaining: list[Asteroid] = []
        for rock in self.asteroids:
            rock.y += rock.vy
            hit = abs(rock.x - self.player_x) < 22 and abs(rock.y - self.player_y) < 22
            if hit:
                if self.shield_active:
                    self.shield_active = False
                    self.score += 5
                    continue
                self.lives -= 1
                if self.lives <= 0:
                    self.alive = False
                continue
            if rock.y <= HEIGHT + rock.radius:
                remaining.append(rock)
            else:
                self.score += 10
        self.asteroids = remaining


def run_self_test() -> int:
    state = GameState(rng_seed=7)
    for _ in range(40):
        state.move(PLAYER_SPEED if state.ticks % 2 == 0 else -PLAYER_SPEED)
        state.step()
    assert state.ticks == 40
    assert state.score > 0 or state.lives < 3
    print(f"Starfield Dodger v{VERSION} self-test OK (ticks={state.ticks}, score={state.score}, lives={state.lives}, audio={state.audio_enabled}, shields={state.shield_charges})")
    return 0


def run_gui() -> int:
    import tkinter as tk

    state = GameState(rng_seed=11)
    root = tk.Tk()
    root.title(f"Starfield Dodger v{VERSION}")
    canvas = tk.Canvas(root, width=WIDTH, height=HEIGHT, bg="#0b1021", highlightthickness=0)
    canvas.pack()

    stars = [(random.Random(99).randint(0, WIDTH), (i * 37) % HEIGHT) for i in range(45)]
    for sx, sy in stars:
        canvas.create_oval(sx, sy, sx + 2, sy + 2, fill="#dbeafe", outline="")

    root.bind("<Left>", lambda _e: state.move(-PLAYER_SPEED))
    root.bind("<Right>", lambda _e: state.move(PLAYER_SPEED))
    root.bind("<space>", lambda _e: state.activate_shield())

    def tick() -> None:
        state.step()
        canvas.delete("dynamic")
        color = "#38bdf8" if not state.shield_active else "#a78bfa"
        px, py = state.player_x, state.player_y
        canvas.create_polygon(px, py - 14, px - 14, py + 12, px + 14, py + 12, fill=color, tags="dynamic")
        for rock in state.asteroids:
            r = rock.radius
            canvas.create_oval(rock.x - r, rock.y - r, rock.x + r, rock.y + r, fill="#f97316", outline="#fed7aa", tags="dynamic")
        hud = f"v{VERSION}  SCORE: {state.score}  LIVES: {state.lives}  SHIELD: {state.shield_charges}"
        canvas.create_text(10, 14, anchor="w", text=hud, fill="#f8fafc", font=("TkDefaultFont", 10, "bold"), tags="dynamic")
        if state.alive:
            root.after(80, tick)
        else:
            canvas.create_text(WIDTH // 2, HEIGHT // 2, text="GAME OVER", fill="#fb7185", font=("TkDefaultFont", 20, "bold"), tags="dynamic")

    tick()
    root.mainloop()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Starfield Dodger demo game")
    parser.add_argument("--self-test", action="store_true", help="Run deterministic headless simulation check")
    args = parser.parse_args()
    return run_self_test() if args.self_test else run_gui()


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def make_png(width: int, height: int, pixel_fn) -> bytes:
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            r, g, b = pixel_fn(x, y)
            raw.extend((r & 255, g & 255, b & 255))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), level=6))
        + _png_chunk(b"IEND", b"")
    )


def make_wav(duration_s: float = 0.25, freq_hz: float = 440.0, rate: int = 16000) -> bytes:
    frames = int(duration_s * rate)
    samples = bytearray()
    for i in range(frames):
        env = max(0.0, 1.0 - (i / frames))
        val = int(12000 * env * math.sin(2.0 * math.pi * freq_hz * i / rate))
        samples.extend(struct.pack("<h", val))
    data = bytes(samples)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + len(data), b"WAVE", b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16, b"data", len(data),
    )
    return header + data


def make_deterministic_bytes(size: int, seed: int) -> bytes:
    rng = random.Random(seed)
    return rng.randbytes(size)


def git(repo: Path, *args: str, payload: bytes | None = None, env_extra: dict[str, str] | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0")
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-C", str(repo), *args],
        input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, env=env, timeout=30,
    )
    return proc.stdout


def commit(repo: Path, author: tuple[str, str], date: str, message: str, committer: tuple[str, str] | None = None) -> str:
    cm = committer or author
    git(repo, "add", "-A")
    git(
        repo, "-c", "commit.gpgsign=false", "commit", "--quiet", "--cleanup=verbatim", "-F", "-",
        payload=message.encode("utf-8"),
        env_extra={
            "GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1], "GIT_AUTHOR_DATE": date,
            "GIT_COMMITTER_NAME": cm[0], "GIT_COMMITTER_EMAIL": cm[1], "GIT_COMMITTER_DATE": date,
        },
    )
    return git(repo, "rev-parse", "HEAD").decode("ascii").strip()


def write_lfs_object(repo: Path, rel_path: str, payload: bytes) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    obj_path = repo / ".git" / "lfs" / "objects" / digest[:2] / digest[2:4] / digest
    obj_path.parent.mkdir(parents=True, exist_ok=True)
    obj_path.write_bytes(payload)
    pointer = (
        f"version https://git-lfs.github.com/spec/v1\n"
        f"oid sha256:{digest}\n"
        f"size {len(payload)}\n"
    )
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(pointer, encoding="utf-8", newline="\n")
    return digest


def make_executable(repo: Path, rel_path: str) -> None:
    git(repo, "add", rel_path)
    git(repo, "update-index", "--chmod=+x", rel_path)


def create_demo_repo(target: Path) -> None:
    if target.exists():
        raise SystemExit(f"Target directory already exists: {target}")
    target.mkdir(parents=True)

    alex = ("Alex Rivera", "alex@example.invalid")
    maya = ("Maya Chen", "maya@example.invalid")
    sam = ("Sam Patel", "sam@example.invalid")

    git(target, "init", "--quiet", "--template=", "--initial-branch=main", "--object-format=sha1")
    git(target, "config", "core.filemode", "true")

    # 1. Initial project scaffold + procedural PNG + executable helper
    (target / "README.md").write_text("# Starfield Dodger\n\nOriginal copyright-free arcade demo for git2lore.\n", encoding="utf-8")
    (target / "src").mkdir()
    (target / "src" / "game.py").write_text(GAME_V1, encoding="utf-8", newline="\n")
    (target / "assets").mkdir()
    (target / "assets" / "Ship.png").write_bytes(
        make_png(32, 32, lambda x, y: (56, 189, 248) if abs(x - 16) <= y // 2 else (11, 16, 33))
    )
    (target / "assets" / "asteroid.png").write_bytes(
        make_png(32, 32, lambda x, y: (249, 115, 22) if (x - 16) ** 2 + (y - 16) ** 2 <= 12 ** 2 else (11, 16, 33))
    )
    (target / "docs").mkdir()
    (target / "docs" / "old_notes.txt").write_text("Temporary prototype scratchpad.\n", encoding="utf-8")
    (target / "tools").mkdir()
    (target / "tools" / "build_check.sh").write_text("#!/bin/sh\npython3 src/game.py --self-test\n", encoding="utf-8", newline="\n")
    make_executable(target, "tools/build_check.sh")
    commit(target, alex, "2026-10-01T09:00:00+02:00", "Initial Starfield Dodger v0.1.0 scaffold\n")

    # 2. Add Git LFS assets (.gitattributes + 2 local LFS v1 payloads)
    (target / ".gitattributes").write_text(
        "assets/*.bin filter=lfs diff=lfs merge=lfs -text\n"
        "assets/starfield_atlas.png filter=lfs diff=lfs merge=lfs -text\n",
        encoding="utf-8", newline="\n",
    )
    write_lfs_object(target, "assets/nebula_hd.bin", make_deterministic_bytes(1_572_864, seed=101))
    write_lfs_object(target, "assets/starfield_atlas.png", make_png(128, 128, lambda x, y: ((x * 2) % 255, (y * 2) % 255, 80)))
    commit(target, maya, "2026-10-02T14:30:00-04:00", "Track high-res nebula and starfield atlas with Git LFS\n")

    # 3. Feature branch for audio support
    git(target, "checkout", "--quiet", "-b", "feature/audio")
    (target / "assets" / "thruster.wav").write_bytes(make_wav(duration_s=0.2, freq_hz=330.0))
    (target / "src" / "game.py").write_text(
        GAME_V1.replace("audio_enabled: bool = False", "audio_enabled: bool = True"),
        encoding="utf-8", newline="\n",
    )
    commit(target, sam, "2026-10-03T11:15:00+00:00", "Add procedural thruster WAV and enable audio flag\n")

    # 4. Mainline cleanup: delete obsolete notes + case-only rename Ship.png -> ship.png
    git(target, "checkout", "--quiet", "main")
    (target / "docs" / "old_notes.txt").unlink()
    git(target, "mv", "assets/Ship.png", "assets/ship.png")
    commit(target, alex, "2026-10-04T16:45:00+02:00", "Remove old notes and normalize ship sprite filename case\n")

    # 5. Merge feature/audio into main preserving two-parent order
    git(
        target, "-c", "commit.gpgsign=false", "merge", "--quiet", "--no-ff", "feature/audio",
        "-m", "Merge feature/audio into main\n",
        env_extra={
            "GIT_AUTHOR_NAME": maya[0], "GIT_AUTHOR_EMAIL": maya[1], "GIT_AUTHOR_DATE": "2026-10-05T10:00:00-04:00",
            "GIT_COMMITTER_NAME": maya[0], "GIT_COMMITTER_EMAIL": maya[1], "GIT_COMMITTER_DATE": "2026-10-05T10:00:00-04:00",
        },
    )

    # 6. Bump to v0.2.0, update LFS atlas, create release branch and annotated tag
    game_v2 = (target / "src" / "game.py").read_text(encoding="utf-8").replace('VERSION = "0.1.0"', 'VERSION = "0.2.0"')
    (target / "src" / "game.py").write_text(game_v2, encoding="utf-8", newline="\n")
    write_lfs_object(target, "assets/nebula_hd.bin", make_deterministic_bytes(1_572_864, seed=202))
    commit(target, alex, "2026-10-06T18:20:00+02:00", "Prepare Starfield Dodger v0.2.0 release assets\n")

    git(target, "branch", "release/v0.2", "HEAD")
    git(
        target, "tag", "-a", "v0.2.0", "-m", "Starfield Dodger v0.2.0 release\n",
        env_extra={
            "GIT_COMMITTER_NAME": alex[0], "GIT_COMMITTER_EMAIL": alex[1], "GIT_COMMITTER_DATE": "2026-10-06T18:25:00+02:00",
        },
    )
    print(f"Created Starfield Dodger demo Git repository at {target}")


def apply_lore_feature(lore_repo: Path) -> None:
    """Apply a genuine post-migration gameplay feature (energy shields, v0.3.0)."""
    game_file = lore_repo / "src" / "game.py"
    text = game_file.read_text(encoding="utf-8")
    updated = (
        text
        .replace('VERSION = "0.2.0"', 'VERSION = "0.3.0"')
        .replace("shield_charges: int = 0", "shield_charges: int = 2")
        .replace(
            "    assert state.score > 0 or state.lives < 3",
            "    assert state.score > 0 or state.lives < 3\n"
            "    shield_test = GameState(rng_seed=1)\n"
            "    assert shield_test.activate_shield() is True\n"
            "    shield_test.asteroids.append(Asteroid(x=shield_test.player_x, y=shield_test.player_y - 18, vy=18))\n"
            "    shield_test.step()\n"
            "    assert shield_test.lives == 3 and shield_test.shield_active is False",
        )
    )
    if updated == text:
        raise SystemExit(f"Expected v0.2.0 game.py in {lore_repo}")
    game_file.write_text(updated, encoding="utf-8", newline="\n")
    (lore_repo / "CHANGELOG_LORE.md").write_text(
        "# Post-Migration Native Lore Development\n\n"
        "- v0.3.0: Enabled starting energy shields (`shield_charges = 2`) with collision self-test.\n",
        encoding="utf-8", newline="\n",
    )
    print(f"Applied v0.3.0 energy shield feature inside {lore_repo}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Create or extend the Starfield Dodger demo project")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--output", type=Path, help="New directory for the disposable Git demo repo")
    group.add_argument("--apply-lore-feature", type=Path, help="Modify a checked-out Lore workspace to add v0.3.0 shields")
    args = parser.parse_args()
    if args.output is not None:
        create_demo_repo(args.output.resolve())
    else:
        apply_lore_feature(args.apply_lore_feature.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
