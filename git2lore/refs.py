"""Account for Git refs that the selected Lore history cannot represent."""

from .preflight import PreflightError, read_git

EXCLUDABLE_REFS = {"tags": "refs/tags/", "notes": "refs/notes/"}
# Root refs are not listed by `git for-each-ref` on Git 2.43/2.44.
ROOT_REFS = (
    "ORIG_HEAD", "FETCH_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
    "REBASE_HEAD", "BISECT_HEAD", "AUTO_MERGE",
)


def read_refs(source):
    """Return every named ref and its direct target, including stash and remote-tracking refs."""
    raw = read_git(source, "for-each-ref", "--format=%(refname)%00%(objectname)")
    found = {}
    for line in raw.splitlines():
        name, oid = line.split(b"\0", 1)
        try:
            found[name.decode("utf-8")] = oid.decode("ascii")
        except UnicodeDecodeError as error:
            raise PreflightError(f"Git ref name is outside UTF-8: {name!r}") from error
    for name in ROOT_REFS:
        oid = read_git(source, "rev-parse", "--verify", "--quiet", name, allow_missing=True).decode("ascii").strip()
        if oid:
            found[name] = oid.splitlines()[0]
    return found


def excluded_refs(source, exclude=frozenset()):
    """Refuse unmigrated refs unless the caller excludes them, and return the recorded refs."""
    found = read_refs(source)
    replace = sorted(name for name in found if name.startswith("refs/replace/"))
    if replace:
        raise PreflightError(
            f"Git replace refs can override objects; found {len(replace)} such as {replace[0]}. "
            "Use a repository without refs/replace"
        )
    for kind, prefix in EXCLUDABLE_REFS.items():
        refs = sorted(name for name in found if name.startswith(prefix))
        if refs and kind not in exclude:
            raise PreflightError(
                f"Lore cannot represent Git {kind}; found {len(refs)} such as {refs[0]}. "
                f"Pass --exclude-{kind} to migrate without them and record them in plan.json and mapping.json"
            )
    other = sorted(
        name for name in found
        if not name.startswith(("refs/heads/", "refs/tags/", "refs/notes/"))
    )
    if other and "other-refs" not in exclude:
        raise PreflightError(
            f"Git has refs outside local branches; found {len(other)} such as {other[0]}. "
            "Pass --exclude-other-refs to migrate without them and record them in plan.json and mapping.json"
        )
    recorded = {
        name: oid for name, oid in found.items()
        if name.startswith(("refs/tags/", "refs/notes/")) or name in other
    }
    return dict(sorted(recorded.items()))


def require_selected_branches(source, all_branches):
    """Refuse linear mode when another local branch name would be omitted."""
    if all_branches:
        return
    raw = read_git(source, "for-each-ref", "--format=%(refname:strip=2)", "refs/heads/")
    branches = []
    for name in raw.splitlines():
        try:
            branches.append(name.decode("utf-8"))
        except UnicodeDecodeError as error:
            raise PreflightError(f"Git branch name is outside UTF-8: {name!r}") from error
    if len(branches) > 1:
        branches.sort()
        raise PreflightError(
            f"Linear mode migrates one local branch, but found {len(branches)} such as {branches[0]!r}. "
            "Pass --all-branches to migrate every local branch"
        )
