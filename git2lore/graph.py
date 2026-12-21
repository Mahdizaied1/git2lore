"""Map selected local Git branches onto Lore's branch and revision model."""

import re
from dataclasses import dataclass

from .preflight import PreflightError, read_git, resolve_tip


@dataclass(frozen=True)
class BranchPlan:
    tip: str
    branches: dict[str, str]
    parents: dict[str, tuple[str, ...]]
    owners: dict[str, str]
    include_remote: str | None = None
    included_remote_refs: frozenset[str] = frozenset()


def linear_plan(tip, commits):
    parents = {commit: tuple(commits[max(0, index - 1):index]) for index, commit in enumerate(commits)}
    return BranchPlan(tip, {"main": tip}, parents, dict.fromkeys(commits, "main"))


def validate_remote_name(remote):
    if (not remote or "/" in remote or "\\" in remote or remote in {".", ".."}
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in remote)):
        raise PreflightError(f"Invalid Git remote name for --include-remote: {remote!r}")
    return remote


def remote_tracking_branches(source, remote):
    """Read non-symbolic remote-tracking branches under refs/remotes/<remote>/ without modifying Git."""
    remote = validate_remote_name(remote)
    prefix = f"refs/remotes/{remote}/"
    raw = read_git(
        source, "for-each-ref", "--format=%(refname:strip=3)%00%(objectname)%00%(symref)", prefix,
    )
    branches = {}
    full_refs = set()
    for line in raw.splitlines():
        name, oid, symref = line.split(b"\0", 2)
        if symref:
            continue
        try:
            branch = name.decode("utf-8")
        except UnicodeDecodeError as error:
            raise PreflightError(f"Git remote-tracking branch name is outside UTF-8: {name!r}") from error
        branches[branch] = oid.decode("ascii")
        full_refs.add(f"{prefix}{branch}")
    if not branches:
        raise PreflightError(
            f"Git remote {remote!r} has no remote-tracking branches under {prefix}"
        )
    return branches, frozenset(full_refs)


def local_branches(source, include_remote=None):
    result = {}
    reserved = {"main"}
    raw = read_git(source, "for-each-ref", "--format=%(refname:strip=2)%00%(objectname)", "refs/heads/")
    for line in raw.splitlines():
        name, oid = line.split(b"\0", 1)
        try:
            branch = name.decode("utf-8")
        except UnicodeDecodeError as error:
            raise PreflightError(f"Git branch name is outside UTF-8: {name!r}") from error
        if (len(name) > 1000 or re.fullmatch(rb"[A-Fa-f0-9]{32}", name)
                or branch != "main" and branch.casefold() in reserved):
            raise PreflightError(f"Git branch name cannot be preserved in Lore: {branch!r}")
        reserved.add(branch.casefold())
        result[branch] = oid.decode("ascii")
    if include_remote is not None:
        remote_branches, _ = remote_tracking_branches(source, include_remote)
        for branch, oid in sorted(remote_branches.items()):
            if branch in result:
                if result[branch] != oid:
                    raise PreflightError(
                        f"Remote-tracking branch 'refs/remotes/{include_remote}/{branch}' ({oid[:12]}) "
                        f"diverges from local branch {branch!r} ({result[branch][:12]}). "
                        "Reconcile them or omit --include-remote"
                    )
                continue
            encoded = branch.encode("utf-8")
            if (len(encoded) > 1000 or re.fullmatch(rb"[A-Fa-f0-9]{32}", encoded)
                    or branch != "main" and branch.casefold() in reserved):
                raise PreflightError(
                    f"Remote-tracking branch 'refs/remotes/{include_remote}/{branch}' cannot be preserved in Lore"
                )
            reserved.add(branch.casefold())
            result[branch] = oid
    return dict(sorted(result.items())), reserved


def assign_branch(owners, parents, tip, name):
    """Give unclaimed commits on this tip's first-parent line an owning branch."""
    while tip is not None and tip not in owners:
        owners[tip] = name
        tip = parents[tip][0] if parents[tip] else None


def branch_plan(source, selection, include_remote=None):
    tip = resolve_tip(source, selection)
    included_remote_refs = frozenset()
    if include_remote is not None:
        _, included_remote_refs = remote_tracking_branches(source, include_remote)
    branches, reserved = local_branches(source, include_remote=include_remote)
    if tip not in branches.values():
        scope = "a local or included remote-tracking Git branch tip" if include_remote else "a local Git branch tip"
        raise PreflightError(f"With --all-branches, the selected tip must be {scope}")
    parents = {}
    roots = []
    selections = ("\n".join(sorted(set(branches.values()))) + "\n").encode("ascii")
    history = read_git(source, "rev-list", "--parents", "--topo-order", "--reverse", "--stdin", payload=selections)
    for record in history.decode("ascii").splitlines():
        commit, *ancestor_ids = record.split()
        if len(ancestor_ids) > 2:
            raise PreflightError(f"Octopus merge {commit} has {len(ancestor_ids)} parents. Lore supports two")
        if any(ancestor not in parents for ancestor in ancestor_ids):
            raise PreflightError(f"Git history is incomplete at {commit}")
        if not ancestor_ids:
            roots.append(commit)
        parents[commit] = tuple(ancestor_ids)
    if len(roots) != 1:
        raise PreflightError("The selected branches must have exactly one common Git root")

    owners = {}
    assign_branch(owners, parents, branches.get("main", tip), "main")
    for name, branch_tip in branches.items():
        assign_branch(owners, parents, branch_tip, name)
    for commit in reversed(parents):
        if commit in owners:
            continue
        # A merged side line can survive even after its original Git branch was deleted.
        name = f"git2lore-{commit}"
        while name.casefold() in reserved:
            name += "-"
        reserved.add(name.casefold())
        assign_branch(owners, parents, commit, name)
    return BranchPlan(tip, branches, parents, owners, include_remote=include_remote, included_remote_refs=included_remote_refs)


def graph_mapping(plan, hashes):
    mapping = {
        "format": 2,
        "tip": plan.tip,
        "branches": {name: {"git": tip, "lore": hashes[tip]} for name, tip in plan.branches.items()},
        "revisions": [{"git": commit, "lore": hashes[commit], "branch": plan.owners[commit]}
                      for commit in plan.parents],
    }
    if plan.include_remote is not None:
        mapping["include_remote"] = plan.include_remote
    return mapping
