"""Exercise the preflight CLI using disposable Git repositories."""

import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.phase0.git_fixture import (
    PGP_SIGNATURE,
    commit_ids,
    create_git_fixture,
    directory_fingerprint,
    git,
    sign_commit,
)

REPOSITORY = Path(__file__).resolve().parents[1]
IDENTITY = {
    "GIT_AUTHOR_NAME": "Preflight Test", "GIT_AUTHOR_EMAIL": "preflight@example.invalid",
    "GIT_COMMITTER_NAME": "Preflight Test", "GIT_COMMITTER_EMAIL": "preflight@example.invalid",
    "GIT_AUTHOR_DATE": "2024-04-01T12:00:00Z", "GIT_COMMITTER_DATE": "2024-04-01T12:00:00Z",
}


class PreflightTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory(prefix="git2lore-preflight-")
        self.addCleanup(directory.cleanup)
        self.workspace = Path(directory.name)
        self.source = self.workspace / "git"
        create_git_fixture(self.source)
        self.commits = commit_ids(self.source)
        self.tree = git(self.source, "rev-parse", "HEAD^{tree}").decode("ascii").strip()

    def run_preflight(self, tip, source=None, *arguments):
        source = self.source if source is None else source
        return subprocess.run(
            [sys.executable, "-B", "-m", "git2lore", "preflight", "--source", str(source), "--tip", tip, *arguments],
            cwd=REPOSITORY, capture_output=True, text=True, timeout=30,
        )

    def commit_tree(self, message, tree, *parents):
        arguments = ["commit-tree", tree, "-m", message]
        for parent in parents:
            arguments.extend(["-p", parent])
        return git(self.source, *arguments, identity=IDENTITY).decode("ascii").strip()

    def assert_rejected(self, result, *messages):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        for message in messages:
            self.assertIn(message, result.stderr)

    def test_reports_ordered_commits_without_touching_source(self):
        # An unstaged edit keeps the preflight independent of the checked-out bytes.
        (self.source / "stable.txt").write_bytes(b"Different worktree bytes\n")
        before = directory_fingerprint(self.source)
        result = self.run_preflight("refs/heads/main")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"tip": self.commits[-1], "commits": self.commits})
        self.assertEqual(directory_fingerprint(self.source), before)
        self.assertEqual(list(self.workspace.iterdir()), [self.source])

    def test_requires_positive_command_timeout(self):
        rejected = self.run_preflight("main", None, "--command-timeout", "0")
        self.assertEqual(rejected.returncode, 2)
        self.assertIn("positive whole number", rejected.stderr)
        accepted = self.run_preflight("main", None, "--command-timeout", "120")
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(json.loads(accepted.stdout)["commits"], self.commits)

    def test_refuses_unicode_normalization_only_rename(self):
        oid = git(self.source, "rev-parse", "HEAD:stable.txt").strip()
        tip = self.commits[-1]
        for name in ("café.txt", "cafe\u0301.txt"):
            tree = git(self.source, "mktree", "-z",
                       payload=b"100644 blob " + oid + b"\t" + name.encode("utf-8") + b"\0").decode("ascii").strip()
            tip = self.commit_tree("Use a different spelling", tree, tip)
        self.assert_rejected(self.run_preflight(tip), "changes the Unicode normalization")

    def test_limits_history_to_selected_tip(self):
        result = self.run_preflight(self.commits[1])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"tip": self.commits[1], "commits": self.commits[:2]})

    def test_rejects_merge_commit(self):
        side = self.commit_tree("Side branch", self.tree, self.commits[0])
        merge = self.commit_tree("Merge side branch", self.tree, self.commits[-1], side)
        result = self.run_preflight(merge)
        self.assert_rejected(result, f"Merge commit {merge}", "2 parents")

    def test_accepts_executable_mode_changes(self):
        git(self.source, "update-index", "--chmod=+x", "stable.txt")
        executable_tree = git(self.source, "write-tree").decode("ascii").strip()
        executable = self.commit_tree("Make stable executable", executable_tree, self.commits[-1])
        restored = self.commit_tree("Restore stable mode", self.tree, executable)
        before = directory_fingerprint(self.source)
        result = self.run_preflight(restored)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["commits"], [*self.commits, executable, restored])
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_refuses_tags_and_notes_unless_explicitly_excluded(self):
        git(self.source, "tag", "v1.0", self.commits[0])
        git(self.source, "tag", "--annotate", "--message=Release", "v2.0", identity=IDENTITY)
        annotated = git(self.source, "rev-parse", "refs/tags/v2.0").decode("ascii").strip()
        self.assert_rejected(self.run_preflight("HEAD"), "Git tags", "found 2", "refs/tags/v1.0", "--exclude-tags")

        git(self.source, "notes", "add", "--message=Reviewed", self.commits[-1], identity=IDENTITY)
        notes = git(self.source, "rev-parse", "refs/notes/commits").decode("ascii").strip()
        self.assert_rejected(self.run_preflight("HEAD", None, "--exclude-tags"), "Git notes", "--exclude-notes")

        before = directory_fingerprint(self.source)
        result = self.run_preflight("HEAD", None, "--exclude-tags", "--exclude-notes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "tip": self.commits[-1], "commits": self.commits,
            "excluded_refs": {"refs/notes/commits": notes, "refs/tags/v1.0": self.commits[0], "refs/tags/v2.0": annotated},
        })
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_refuses_unselected_branches_and_other_refs_unless_explicit(self):
        git(self.source, "branch", "feature")
        self.assert_rejected(self.run_preflight("HEAD"), "found 2", "feature", "--all-branches")
        branched = self.run_preflight("HEAD", None, "--all-branches")
        self.assertEqual(branched.returncode, 0, branched.stderr)
        git(self.source, "branch", "-d", "feature")

        git(self.source, "update-ref", "refs/remotes/origin/main", self.commits[-1])
        self.assert_rejected(self.run_preflight("HEAD"), "refs/remotes/origin/main", "--exclude-other-refs")
        remote = self.run_preflight("HEAD", None, "--exclude-other-refs")
        self.assertEqual(remote.returncode, 0, remote.stderr)
        self.assertEqual(json.loads(remote.stdout)["excluded_refs"], {"refs/remotes/origin/main": self.commits[-1]})

        (self.source / "stash.txt").write_bytes(b"stashed\n")
        git(self.source, "stash", "push", "--quiet", "--include-untracked", "--message=wip", identity=IDENTITY)
        stash = git(self.source, "rev-parse", "refs/stash").decode("ascii").strip()
        self.assert_rejected(self.run_preflight("HEAD"), "refs outside local branches", "--exclude-other-refs")
        recorded = self.run_preflight("HEAD", None, "--exclude-other-refs")
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertEqual(json.loads(recorded.stdout)["excluded_refs"]["refs/stash"], stash)

        git(self.source, "replace", self.commits[-1], self.commits[0])
        self.assert_rejected(self.run_preflight("HEAD", None, "--exclude-other-refs"), "replace refs", "refs/replace/")

    def test_distinguishes_orig_head_branch_from_root_ref(self):
        git(self.source, "branch", "-m", "ORIG_HEAD")
        result = self.run_preflight("HEAD")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("excluded_refs", json.loads(result.stdout))

        git(self.source, "update-ref", "ORIG_HEAD", self.commits[0])
        self.assert_rejected(self.run_preflight("HEAD"), "ORIG_HEAD", "--exclude-other-refs")
        recorded = self.run_preflight("HEAD", None, "--exclude-other-refs")
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertEqual(json.loads(recorded.stdout)["excluded_refs"], {"ORIG_HEAD": self.commits[0]})

    def test_records_all_merge_head_targets_and_refuses_malformed_entries(self):
        merge_head = self.source / ".git" / "MERGE_HEAD"
        targets = self.commits[:2]
        merge_head.write_bytes(("\n".join(targets) + "\n").encode("ascii"))
        before = directory_fingerprint(self.source)
        self.assert_rejected(self.run_preflight("HEAD"), "MERGE_HEAD", "--exclude-other-refs")
        recorded = self.run_preflight("HEAD", None, "--exclude-other-refs")
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        self.assertEqual(json.loads(recorded.stdout)["excluded_refs"], {"MERGE_HEAD": targets})
        self.assertEqual(directory_fingerprint(self.source), before)

        with merge_head.open("ab") as handle:
            handle.write(b"invalid\n")
        malformed = self.run_preflight("HEAD", None, "--exclude-other-refs")
        self.assert_rejected(malformed, "Invalid Git MERGE_HEAD entry 3")

    def test_refuses_signed_commits_unless_explicitly_excluded(self):
        signed = sign_commit(self.source, self.commits[1], *PGP_SIGNATURE)
        middle = self.commit_tree("Unsigned child", self.tree, signed)
        both = sign_commit(self.source, self.commit_tree("Dual-signed child", self.tree, middle),
                           *PGP_SIGNATURE, "gpgsig-sha256 -----BEGIN SSH SIGNATURE-----", " U1NIU0lH",
                           " -----END SSH SIGNATURE-----")
        self.assert_rejected(self.run_preflight(both), f"Commit {signed} is signed (gpgsig)", "--exclude-signatures")

        before = directory_fingerprint(self.source)
        result = self.run_preflight(both, None, "--exclude-signatures")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {
            "tip": both, "commits": [self.commits[0], signed, middle, both], "excluded_signatures": [signed, both],
        })
        self.assertEqual(directory_fingerprint(self.source), before)

        twice = sign_commit(self.source, self.commits[1], *PGP_SIGNATURE, *PGP_SIGNATURE)
        self.assert_rejected(self.run_preflight(twice, None, "--exclude-signatures"), "duplicate Git header 'gpgsig'")
        stray = sign_commit(self.source, self.commits[1], "encoding ISO-8859-1", " continued")
        self.assert_rejected(self.run_preflight(stray, None, "--exclude-signatures"), "header 'encoding'")
        orphan = sign_commit(self.source, self.commits[1], " continuation without a signature")
        self.assert_rejected(self.run_preflight(orphan, None, "--exclude-signatures"), "header ''")

    def test_reports_package_version(self):
        from git2lore import __version__

        result = subprocess.run([sys.executable, "-B", "-m", "git2lore", "--version"],
                                cwd=REPOSITORY, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), f"git2lore {__version__}")

    def test_rejects_shallow_clone(self):
        shallow = self.workspace / "shallow"
        git(self.workspace, "clone", "--quiet", "--depth=1", self.source.as_uri(), str(shallow))
        self.assert_rejected(self.run_preflight("HEAD", shallow), "Shallow Git history")

    def test_rejects_grafts_that_can_hide_parents(self):
        info = self.source / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "grafts").write_text(f"{self.commits[-1]}\n", encoding="ascii")
        self.assert_rejected(self.run_preflight("HEAD"), "grafts can override commit parents")

    def test_rejects_non_utf8_committed_path(self):
        blob = git(self.source, "rev-parse", "HEAD:stable.txt").strip()
        entries = b"100644 blob " + blob + b"\tinvalid-\xff.txt\0"
        tree = git(self.source, "mktree", "-z", payload=entries).decode("ascii").strip()
        commit = self.commit_tree("Add a non-UTF-8 path", tree, self.commits[-1])
        self.assert_rejected(self.run_preflight(commit), commit, "path outside UTF-8")

    def test_accepts_bare_repository(self):
        bare = self.workspace / "bare.git"
        git(self.workspace, "clone", "--quiet", "--bare", str(self.source), str(bare))
        result = self.run_preflight("HEAD", bare)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["commits"], self.commits)

    def test_rejects_invalid_tip(self):
        self.assert_rejected(self.run_preflight("does-not-exist"), "rev-parse", "does-not-exist")

    def test_rejects_subdirectory_as_source(self):
        self.assert_rejected(self.run_preflight("HEAD", self.source / "assets"), "repository root")

    def test_detects_linked_worktree_root_refs_in_both_directions(self):
        linked = self.workspace / "linked-wt"
        git(self.source, "worktree", "add", "--quiet", "-b", "wt-side", str(linked), self.commits[0])
        # Dirty linked worktree ORIG_HEAD and MERGE_HEAD while keeping main worktree clean.
        git(linked, "reset", "--quiet", "--hard", "HEAD")
        wt_merge = Path(git(linked, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").decode("utf-8").strip())
        wt_merge.write_text(f"{self.commits[1]}\n{self.commits[2]}\n", encoding="ascii")
        wt_label = wt_merge.parent.name

        before = directory_fingerprint(self.source)
        self.assert_rejected(self.run_preflight("HEAD", None, "--all-branches"), f"worktree/{wt_label}/", "--exclude-other-refs")
        recorded = self.run_preflight("HEAD", None, "--all-branches", "--exclude-other-refs")
        self.assertEqual(recorded.returncode, 0, recorded.stderr)
        excluded = json.loads(recorded.stdout)["excluded_refs"]
        self.assertEqual(excluded[f"worktree/{wt_label}/ORIG_HEAD"], self.commits[0])
        self.assertEqual(excluded[f"worktree/{wt_label}/MERGE_HEAD"], [self.commits[1], self.commits[2]])
        # Never leak local filesystem paths in excluded_refs keys or values.
        self.assertNotIn(str(linked), json.dumps(excluded))
        self.assertEqual(directory_fingerprint(self.source), before)

        # Now dirty main worktree ORIG_HEAD and inspect from the linked worktree.
        git(self.source, "reset", "--quiet", "--hard", "HEAD")
        from_linked = self.run_preflight("wt-side", linked, "--all-branches")
        self.assert_rejected(from_linked, "found 3", "--exclude-other-refs")
        recorded_linked = self.run_preflight("wt-side", linked, "--all-branches", "--exclude-other-refs")
        self.assertEqual(recorded_linked.returncode, 0, recorded_linked.stderr)
        self.assertEqual(json.loads(recorded_linked.stdout)["excluded_refs"]["worktree/main/ORIG_HEAD"], self.commits[-1])

    def test_rejects_del_control_char_in_path(self):
        blob = git(self.source, "rev-parse", "HEAD:stable.txt").strip()
        entries = b"100644 blob " + blob + b"\tbad\x7fname.txt\0"
        tree = git(self.source, "mktree", "-z", payload=entries).decode("ascii").strip()
        commit = self.commit_tree("Add path with DEL", tree, self.commits[-1])
        self.assert_rejected(self.run_preflight(commit), commit, "unsupported path")

    def test_help_commands_document_remote_auth_and_progress(self):
        for args, needles in (
            (["--help"], ("fetch-lore", "preflight", "migrate", "verify", "grpcs://")),
            (["fetch-lore", "--help"], ("--output", "--server")),
            (["preflight", "--help"], ("--include-remote", "--exclude-other-refs", "--command-timeout")),
            (["migrate", "--help"], ("--include-remote", "--remote-url", "--ca-cert", "--access-token-file", "--progress", "--quiet")),
            (["verify", "--help"], ("--include-remote", "--remote-url", "--ca-cert", "--access-token-file", "--progress", "--quiet")),
        ):
            res = subprocess.run([sys.executable, "-B", "-m", "git2lore", *args],
                                 cwd=REPOSITORY, capture_output=True, text=True, timeout=30)
            self.assertEqual(res.returncode, 0, res.stderr)
            for needle in needles:
                self.assertIn(needle, res.stdout)
        # Ensure top-level epilog pairs --archive-excluded consistently across migrate and verify.
        top = subprocess.run([sys.executable, "-B", "-m", "git2lore", "--help"],
                             cwd=REPOSITORY, capture_output=True, text=True, timeout=30).stdout
        migrate_line = next(ln for ln in top.splitlines() if "--archive-excluded" in ln and "migrate" in ln)
        verify_line = next(ln for ln in top.splitlines() if "git2lore verify" in ln)
        self.assertIn("--archive-excluded", migrate_line)
        self.assertIn("--archive-excluded", verify_line)

    def test_reports_all_missing_exclusions_and_hard_issues_in_one_pass(self):
        signed = sign_commit(self.source, self.commits[1], *PGP_SIGNATURE)
        tip = self.commit_tree("After signed", self.tree, signed)
        git(self.source, "update-ref", "refs/heads/main", tip)
        git(self.source, "branch", "side", self.commits[0])
        git(self.source, "tag", "v1.0", self.commits[0])
        git(self.source, "update-ref", "ORIG_HEAD", self.commits[0])
        git(self.source, "update-ref", "refs/remotes/origin/upstream-only", self.commits[0])

        res = self.run_preflight("main")
        self.assert_rejected(
            res,
            "Preflight found",
            "Git tags",
            "refs outside local branches",
            "upstream-only",
            "--include-remote origin",
            "Linear mode migrates one local branch",
            f"Commit {signed} is signed (gpgsig)",
            "Suggested flags:",
            "--exclude-tags",
            "--exclude-other-refs",
            "--all-branches",
            "--exclude-signatures",
        )

        # Mixed excludable + hard unsupported feature (symlink) also reported together.
        blob = git(self.source, "rev-parse", "HEAD:stable.txt").strip()
        sym_tree = git(self.source, "mktree", "-z", payload=b"120000 blob " + blob + b"\tlink\0").decode("ascii").strip()
        sym_commit = self.commit_tree("Add symlink", sym_tree, tip)
        git(self.source, "update-ref", "refs/heads/main", sym_commit)
        mixed = self.run_preflight("main", None, "--all-branches")
        self.assert_rejected(mixed, "Preflight found", "Git tags", "120000", "Additional unsupported Git conditions")

    def test_include_remote_adds_unbranched_refs_read_only_and_refuses_conflicts(self):
        side = self.commit_tree("Remote only commit", self.tree, self.commits[0])
        git(self.source, "update-ref", "refs/remotes/origin/main", self.commits[-1])
        git(self.source, "update-ref", "refs/remotes/origin/3.x", side)
        git(self.source, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

        # Requires --all-branches
        self.assert_rejected(self.run_preflight("main", None, "--include-remote", "origin"), "Pass --all-branches with --include-remote")
        # Unknown remote refused
        self.assert_rejected(self.run_preflight("main", None, "--all-branches", "--include-remote", "nope"), "no remote-tracking branches")

        before = directory_fingerprint(self.source)
        res = self.run_preflight("main", None, "--all-branches", "--include-remote", "origin", "--exclude-other-refs")
        self.assertEqual(res.returncode, 0, res.stderr)
        plan = json.loads(res.stdout)
        self.assertEqual(plan["include_remote"], "origin")
        self.assertEqual(plan["branches"], {"3.x": side, "main": self.commits[-1]})
        self.assertIn(side, plan["commits"])
        # Symref origin/HEAD stays accounted for under excluded_refs; included refs/remotes/origin/3.x does not.
        self.assertIn("refs/remotes/origin/HEAD", plan["excluded_refs"])
        self.assertNotIn("refs/remotes/origin/3.x", plan["excluded_refs"])
        self.assertEqual(directory_fingerprint(self.source), before)

        # Divergent local vs remote tip must be refused explicitly
        git(self.source, "update-ref", "refs/remotes/origin/main", self.commits[0])
        self.assert_rejected(
            self.run_preflight("main", None, "--all-branches", "--include-remote", "origin", "--exclude-other-refs"),
            "diverges from local branch",
            "refs/remotes/origin/main",
        )
