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


def linear_plan(tip, commits):
    parents = {commit: tuple(commits[max(0, index - 1):index]) for index, commit in enumerate(commits)}
    return BranchPlan(tip, {"main": tip}, parents, dict.fromkeys(commits, "main"))


def local_branches(source):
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
    return result, reserved


def assign_branch(owners, parents, tip, name):
    """Give unclaimed commits on this tip's first-parent line an owning branch."""
    while tip is not None and tip not in owners:
        owners[tip] = name
        tip = parents[tip][0] if parents[tip] else None


def branch_plan(source, selection):
    tip = resolve_tip(source, selection)
    branches, reserved = local_branches(source)
    if tip not in branches.values():
        raise PreflightError("With --all-branches, the selected tip must be a local Git branch tip")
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
    return BranchPlan(tip, branches, parents, owners)


def graph_mapping(plan, hashes):
    return {
        "format": 2,
        "tip": plan.tip,
        "branches": {name: {"git": tip, "lore": hashes[tip]} for name, tip in plan.branches.items()},
        "revisions": [{"git": commit, "lore": hashes[commit], "branch": plan.owners[commit]}
                      for commit in plan.parents],
    }
