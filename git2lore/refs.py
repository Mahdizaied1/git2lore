"""Account for Git refs that the selected Lore history cannot represent."""

import os
import re
from pathlib import Path

from .preflight import PreflightError, read_git

EXCLUDABLE_REFS = {"tags": "refs/tags/", "notes": "refs/notes/"}
# Root refs are not listed by `git for-each-ref` on Git 2.43/2.44.
ROOT_REFS = (
    "ORIG_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "BISECT_HEAD", "AUTO_MERGE",
)
MULTI_TARGET_REFS = ("FETCH_HEAD", "MERGE_HEAD")
OBJECT_ID = re.compile(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _parse_pseudoref_bytes(raw_bytes, name, label):
    targets = []
    for index, entry in enumerate(raw_bytes.splitlines(), start=1):
        # FETCH_HEAD also contains a merge flag and a source description.
        oid = entry.split(b"\t", 1)[0] if name == "FETCH_HEAD" else entry
        if not OBJECT_ID.fullmatch(oid):
            raise PreflightError(f"Invalid Git {label} entry {index}. Expected an object ID")
        targets.append(oid.decode("ascii"))
    return targets


def read_pseudoref_targets(source, name):
    """Read each entry in a Git-managed multi-target root file in order."""
    raw_path = read_git(source, "rev-parse", "--path-format=absolute", "--git-path", name)
    path = Path(os.fsdecode(raw_path.rstrip(b"\r\n")))
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError:
        return []
    return _parse_pseudoref_bytes(raw_bytes, name, name)


def _read_sibling_worktree_root_refs(source, found):
    git_dir = Path(os.fsdecode(read_git(source, "rev-parse", "--path-format=absolute", "--git-dir").rstrip(b"\r\n"))).resolve()
    common_dir = Path(os.fsdecode(read_git(source, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\r\n"))).resolve()
    siblings = []
    if git_dir != common_dir:
        siblings.append(("main", common_dir))
    worktrees_dir = common_dir / "worktrees"
    if worktrees_dir.is_dir():
        for child in sorted(worktrees_dir.iterdir(), key=lambda entry: entry.name):
            if child.is_dir() and child.resolve() != git_dir:
                siblings.append((child.name, child.resolve()))
    for label, wt_git_dir in siblings:
        for name in ROOT_REFS:
            ref_path = wt_git_dir / name
            if not ref_path.is_file():
                continue
            raw = ref_path.read_bytes().strip()
            key = f"worktree/{label}/{name}"
            if OBJECT_ID.fullmatch(raw):
                found[key] = raw.decode("ascii")
            elif raw.startswith(b"ref: "):
                target = raw[5:].decode("utf-8", errors="replace").strip()
                oid = read_git(source, "rev-parse", "--verify", "--end-of-options", target)
                found[key] = oid.decode("ascii").strip()
            else:
                raise PreflightError(f"Invalid Git {key} content. Expected an object ID or symref")
        for name in MULTI_TARGET_REFS:
            ref_path = wt_git_dir / name
            if not ref_path.is_file():
                continue
            key = f"worktree/{label}/{name}"
            targets = _parse_pseudoref_bytes(ref_path.read_bytes(), name, key)
            if targets:
                found[key] = targets if len(targets) > 1 else targets[0]


def read_refs(source):
    """Return ref targets as strings or, for multi-target pseudorefs, lists."""
    raw = read_git(source, "for-each-ref", "--format=%(refname)%00%(objectname)")
    found = {}
    for line in raw.splitlines():
        name, oid = line.split(b"\0", 1)
        try:
            found[name.decode("utf-8")] = oid.decode("ascii")
        except UnicodeDecodeError as error:
            raise PreflightError(f"Git ref name is outside UTF-8: {name!r}") from error
    for name in ROOT_REFS:
        # An exact lookup avoids resolving e.g. refs/heads/ORIG_HEAD as the root ref.
        if read_git(source, "show-ref", "--exists", name, missing_status=2) is not None:
            # Git 2.43 accepts root refs in --exists, but not in show-ref --verify.
            oid = read_git(source, "rev-parse", "--verify", "--end-of-options", name)
            found[name] = oid.decode("ascii").strip()
    for name in MULTI_TARGET_REFS:
        targets = read_pseudoref_targets(source, name)
        if targets:
            found[name] = targets if len(targets) > 1 else targets[0]
    _read_sibling_worktree_root_refs(source, found)
    return found


def audit_refs(source, exclude=frozenset(), included_remote_refs=frozenset()):
    """Inspect all refs without aborting early, returning (recorded, issues, suggested_flags)."""
    found = read_refs(source)
    issues = []
    suggested_flags = []
    replace = sorted(name for name in found if name.startswith("refs/replace/"))
    if replace:
        issues.append(
            f"Git replace refs can override objects; found {len(replace)} such as {replace[0]}. "
            "Use a repository without refs/replace"
        )
    for kind, prefix in EXCLUDABLE_REFS.items():
        refs = sorted(name for name in found if name.startswith(prefix))
        if refs and kind not in exclude:
            issues.append(
                f"Lore cannot represent Git {kind}; found {len(refs)} such as {refs[0]}. "
                f"Pass --exclude-{kind} to migrate without them and record them in plan.json and mapping.json"
            )
            suggested_flags.append(f"--exclude-{kind}")
    other = sorted(
        name for name in found
        if not name.startswith(("refs/heads/", "refs/tags/", "refs/notes/"))
        and name not in included_remote_refs
    )
    if other and "other-refs" not in exclude:
        local_names = {name[len("refs/heads/"):] for name in found if name.startswith("refs/heads/")}
        extra_remotes = []
        for name in other:
            if not name.startswith("refs/remotes/"):
                continue
            parts = name.split("/", 3)
            if len(parts) == 4 and parts[3] != "HEAD" and parts[3] not in local_names:
                extra_remotes.append((parts[2], name))
        extra_hint = ""
        if extra_remotes:
            first_remote, first_ref = extra_remotes[0]
            extra_hint = (
                f" (including {len(extra_remotes)} remote-tracking branch(es) without local branches, "
                f"e.g. {first_ref}; pass --all-branches --include-remote {first_remote} to migrate them "
                "read-only without modifying Git, or --exclude-other-refs to omit and record them)"
            )
        issues.append(
            f"Git has refs outside local branches; found {len(other)} such as {other[0]}{extra_hint}. "
            "Pass --exclude-other-refs to migrate without them and record them in plan.json and mapping.json"
        )
        suggested_flags.append("--exclude-other-refs")
    recorded = {
        name: oid for name, oid in found.items()
        if name.startswith(("refs/tags/", "refs/notes/")) or name in other
    }
    return dict(sorted(recorded.items())), issues, suggested_flags


def excluded_refs(source, exclude=frozenset(), included_remote_refs=frozenset()):
    """Refuse unmigrated refs unless the caller excludes them, and return the recorded refs."""
    recorded, issues, _ = audit_refs(source, exclude, included_remote_refs)
    if issues:
        raise PreflightError(issues[0])
    return recorded


def check_selected_branches(source, all_branches):
    """Return (issue, suggested_flag) if linear mode would omit extra local branches."""
    if all_branches:
        return None, None
    raw = read_git(source, "for-each-ref", "--format=%(refname:strip=2)", "refs/heads/")
    branches = []
    for name in raw.splitlines():
        try:
            branches.append(name.decode("utf-8"))
        except UnicodeDecodeError as error:
            raise PreflightError(f"Git branch name is outside UTF-8: {name!r}") from error
    if len(branches) > 1:
        branches.sort()
        return (
            f"Linear mode migrates one local branch, but found {len(branches)} such as {branches[0]!r}. "
            "Pass --all-branches to migrate every local branch",
            "--all-branches",
        )
    return None, None


def require_selected_branches(source, all_branches):
    """Refuse linear mode when another local branch name would be omitted."""
    issue, _ = check_selected_branches(source, all_branches)
    if issue is not None:
        raise PreflightError(issue)


def check_detached_heads(source, commits, excluded, exclude):
    """Check detached worktree tips; return (issue, suggested_flag) when unexcluded."""
    heads = []
    worktrees = read_git(source, "worktree", "list", "--porcelain", "-z")
    for record in worktrees.split(b"\0\0"):
        fields = record.split(b"\0")
        if b"detached" not in fields:
            continue
        oid = next((field[5:] for field in fields if field.startswith(b"HEAD ")), b"")
        if not OBJECT_ID.fullmatch(oid):
            raise PreflightError("Git reported a detached worktree without a valid HEAD object ID")
        commit = oid.decode("ascii")
        if commit not in commits:
            heads.append(commit)
    if heads:
        if "other-refs" not in exclude:
            return (
                f"Git worktree detached HEAD {heads[0]} is outside the selected history. "
                "Include it in the selected history or pass --exclude-other-refs to record its omission",
                "--exclude-other-refs",
            )
        excluded["detached HEAD"] = heads[0] if len(heads) == 1 else sorted(heads)
    return None, None


def record_detached_heads(source, commits, excluded, exclude):
    """Account for detached worktree tips that the selected graph does not reach."""
    issue, _ = check_detached_heads(source, commits, excluded, exclude)
    if issue is not None:
        raise PreflightError(issue)
