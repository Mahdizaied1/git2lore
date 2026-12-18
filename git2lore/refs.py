"""Account for Git tags and notes, which Lore 0.16.0 has no way to represent."""

from .preflight import PreflightError, read_git

EXCLUDABLE_REFS = {"tags": "refs/tags/", "notes": "refs/notes/"}


def excluded_refs(source, exclude=frozenset()):
    """Refuse tags and notes unless the caller excludes them, and return the excluded refs and targets."""
    raw = read_git(source, "for-each-ref", "--format=%(refname)%00%(objectname)", *EXCLUDABLE_REFS.values())
    found = {}
    for line in raw.splitlines():
        name, oid = line.split(b"\0", 1)
        try:
            found[name.decode("utf-8")] = oid.decode("ascii")
        except UnicodeDecodeError as error:
            raise PreflightError(f"Git ref name is outside UTF-8: {name!r}") from error
    for kind, prefix in EXCLUDABLE_REFS.items():
        refs = sorted(name for name in found if name.startswith(prefix))
        if refs and kind not in exclude:
            raise PreflightError(
                f"Lore cannot represent Git {kind}; found {len(refs)} such as {refs[0]}. "
                f"Pass --exclude-{kind} to migrate without them and record them in plan.json and mapping.json"
            )
    return dict(sorted(found.items()))
