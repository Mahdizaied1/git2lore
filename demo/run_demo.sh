#!/usr/bin/env bash
set -euo pipefail

WHEEL=""
WORKDIR=""
TRANSCRIPT=""
VERIFY_REPORT=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --wheel) WHEEL="$2"; shift 2 ;;
    --workdir) WORKDIR="$2"; shift 2 ;;
    --transcript) TRANSCRIPT="$2"; shift 2 ;;
    --verify-report) VERIFY_REPORT="$2"; shift 2 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$WHEEL" ]]; then
  echo "Usage: $0 --wheel <path-to-git2lore.whl> [--workdir <new-dir>] [--transcript <file>] [--verify-report <json>]" >&2
  exit 2
fi

if [[ -z "$WORKDIR" ]]; then
  WORKDIR="$(mktemp -d -u "${TMPDIR:-/tmp}/git2lore-demo-XXXXXX")"
fi
if [[ -e "$WORKDIR" ]]; then
  echo "Workdir already exists: $WORKDIR" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CREATOR="$SCRIPT_DIR/create_starfield_demo.py"
WHEEL="$(realpath "$WHEEL")"
mkdir -p "$WORKDIR/bin"
WORKDIR="$(realpath "$WORKDIR")"
VENV="$WORKDIR/venv"
SOURCE_REPO="$WORKDIR/starfield-git"
OUT_DIR="$WORKDIR/starfield-lore-out"
LORE_WORK="$WORKDIR/starfield-lore-work"
LORE_CLI="$WORKDIR/bin/lore"

sanitize() {
  python3 -c '
import sys
wd, wh, home, user = sys.argv[1:5]
for line in sys.stdin:
    line = line.replace(wd, "<DEMO_WORKDIR>").replace(wh, "<WHEEL>")
    if home:
        line = line.replace(home, "<USER_HOME>")
    if user and user not in ("root", "user"):
        line = line.replace(user, "<USER>")
    sys.stdout.write(line)
' "$WORKDIR" "$WHEEL" "${HOME:-}" "${USER:-}"
}

if [[ -n "$TRANSCRIPT" ]]; then
  : > "$TRANSCRIPT"
fi
emit() {
  local clean
  clean="$(printf '%s\n' "$*" | sanitize)"
  printf '%s\n' "$clean"
  if [[ -n "$TRANSCRIPT" ]]; then
    printf '%s\n' "$clean" >> "$TRANSCRIPT"
  fi
}

run_step() {
  local label="$1"
  shift
  emit ""
  emit "=== $label ==="
  local output status=0
  output="$("$@" 2>&1)" || status=$?
  printf '%s\n' "$output" | sanitize | {
    if [[ -n "$TRANSCRIPT" ]]; then tee -a "$TRANSCRIPT"; else cat; fi
  }
  return "$status"
}

emit "git2lore Starfield Dodger Demo (Ubuntu Bash)"
emit "Platform: $(uname -srm)"

PY312="$(command -v python3.12 || command -v python3)"
run_step "1. Create clean Python 3.12 venv" "$PY312" -m venv "$VENV"
PY="$VENV/bin/python"
G2L="$VENV/bin/git2lore"

run_step "2. Install release wheel with lore extra" bash -c "\"$PY\" -m pip install --quiet \"${WHEEL}[lore]\" && \"$G2L\" --version"
run_step "3. Download pinned Lore CLI via git2lore fetch-lore (SHA-256 verified)" bash -c "\"$G2L\" fetch-lore --output \"$LORE_CLI\" && \"$LORE_CLI\" --version"
run_step "4. Create Starfield Dodger Git repository and run pre-migration self-test" bash -c "\"$PY\" -B \"$CREATOR\" --output \"$SOURCE_REPO\" && \"$PY\" -B \"$SOURCE_REPO/src/game.py\" --self-test"

FP_SCRIPT='
import hashlib, sys
from pathlib import Path
root = Path(sys.argv[1])
h = hashlib.sha256()
for p in sorted(root.rglob("*")):
    rel = p.relative_to(root).as_posix().encode("utf-8")
    h.update(len(rel).to_bytes(8, "big") + rel)
    if p.is_dir():
        h.update(b"d")
    else:
        h.update(b"f" + hashlib.sha256(p.read_bytes()).digest())
print(h.hexdigest())
'
FP_BEFORE="$("$PY" -c "$FP_SCRIPT" "$SOURCE_REPO")"
emit "Source Git SHA-256 fingerprint (before): $FP_BEFORE"

run_step "5. Inspect original Git history" git -C "$SOURCE_REPO" log --graph --decorate --oneline --all
run_step "6a. Preflight without exclusions (expected refusal for tag v0.2.0 and ORIG_HEAD)" "$G2L" preflight --source "$SOURCE_REPO" --tip main --all-branches || true
run_step "6b. Preflight with --all-branches --exclude-tags --exclude-other-refs" "$G2L" preflight --source "$SOURCE_REPO" --tip main --all-branches --exclude-tags --exclude-other-refs
run_step "7. Migrate to offline Lore repository with lossless excluded-archive sidecar" "$G2L" migrate --source "$SOURCE_REPO" --tip main --output "$OUT_DIR" --all-branches --exclude-tags --exclude-other-refs --archive-excluded --progress

emit ""
emit "=== 8. Independent verification via git2lore verify ==="
VERIFY_OUT="$("$G2L" verify --source "$SOURCE_REPO" --tip main --output "$OUT_DIR" --lore "$LORE_CLI" --all-branches --exclude-tags --exclude-other-refs --archive-excluded --progress 2>&1)"
printf '%s\n' "$VERIFY_OUT" | sanitize | { if [[ -n "$TRANSCRIPT" ]]; then tee -a "$TRANSCRIPT"; else cat; fi; }
if [[ -n "$VERIFY_REPORT" ]]; then
  printf '%s\n' "$VERIFY_OUT" | grep -v '^\[git2lore\]' > "$VERIFY_REPORT"
fi

run_step "9. Inspect native Lore branches and history" bash -c "\"$LORE_CLI\" --offline --no-pager --repository \"$OUT_DIR/lore\" branch list && \"$LORE_CLI\" --offline --no-pager --repository \"$OUT_DIR/lore\" revision history 10 --branch main"

FP_AFTER="$("$PY" -c "$FP_SCRIPT" "$SOURCE_REPO")"
emit ""
emit "=== 10. Source immutability check ==="
emit "Source Git SHA-256 fingerprint (after):  $FP_AFTER"
if [[ "$FP_BEFORE" != "$FP_AFTER" ]]; then
  echo "Source Git repository was modified!" >&2
  exit 1
fi
emit "UNCHANGED: source Git repository is byte-identical before and after migration."

run_step "11. Continue native development in a disposable copy of the Lore repository" bash -c "
  cp -a \"$OUT_DIR/lore\" \"$LORE_WORK\"
  \"$LORE_CLI\" --offline --no-pager --repository \"$LORE_WORK\" sync --reset
  \"$PY\" -B \"$LORE_WORK/src/game.py\" --self-test
  \"$PY\" -B \"$CREATOR\" --apply-lore-feature \"$LORE_WORK\"
  \"$PY\" -B \"$LORE_WORK/src/game.py\" --self-test
  cd \"$LORE_WORK\"
  \"$LORE_CLI\" --offline --no-pager stage src/game.py CHANGELOG_LORE.md
  \"$LORE_CLI\" --offline --no-pager commit \"Enable energy shields for v0.3.0\"
  \"$LORE_CLI\" --offline --no-pager revision history 5 --branch main
"

emit ""
emit "DEMO RESULT: PASS"
