"""Adversarial regression tests for migration fidelity, verification, LFS, safety and recovery."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.phase0.git_fixture import commit, commit_ids, create_git_fixture, directory_fingerprint, git

ROOT = Path(__file__).resolve().parents[1]
LORE_CLI = os.environ.get("GIT2LORE_LORE_CLI")
SDK_AVAILABLE = importlib.util.find_spec("lore") is not None


class AdversarialAuditTestBase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="git2lore-audit-")
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        self.source = self.workspace / "git"
        self.output = self.workspace / "out"
        create_git_fixture(self.source)

    def run_cli(self, *arguments, source=None, tip="refs/heads/main"):
        return subprocess.run(
            [sys.executable, "-B", "-m", "git2lore", arguments[0], "--source", str(source or self.source),
             "--tip", tip, *arguments[1:]],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=180,
        )

    def commit_with_raw(self, tree, parents, headers_extra, message,
                        author="Alice <alice@example.com> 1704067200 +0000",
                        committer="Bob <bob@example.com> 1704067200 +0000"):
        lines = [f"tree {tree}"]
        for parent in parents:
            lines.append(f"parent {parent}")
        lines.append(f"author {author}")
        lines.append(f"committer {committer}")
        lines.extend(headers_extra)
        payload = ("\n".join(lines) + "\n\n").encode("utf-8") + message
        return git(self.source, "hash-object", "-t", "commit", "-w", "--stdin", payload=payload).decode("ascii").strip()


class PreflightAdversarialTest(AdversarialAuditTestBase):
    def test_preflight_rejects_gpgsig_case_collision_reserved_name_and_missing_lfs(self):
        base = commit_ids(self.source)[-1]
        tree = git(self.source, "rev-parse", "HEAD^{tree}").decode("ascii").strip()

        signed = self.commit_with_raw(
            tree, [base],
            ["gpgsig -----BEGIN PGP SIGNATURE-----", " ", " fake", " -----END PGP SIGNATURE-----"],
            b"Signed commit\n",
        )
        res_sig = self.run_cli("preflight", tip=signed)
        self.assertEqual(res_sig.returncode, 1)
        self.assertIn("gpgsig", res_sig.stderr)

        blob = git(self.source, "rev-parse", "HEAD:stable.txt").strip()
        collide_tree = git(
            self.source, "mktree", "-z",
            payload=b"100644 blob " + blob + b"\tDup.txt\0" + b"100644 blob " + blob + b"\tdup.txt\0",
        ).decode("ascii").strip()
        collide = self.commit_with_raw(collide_tree, [base], [], b"Case collision\n")
        res_col = self.run_cli("preflight", tip=collide)
        self.assertEqual(res_col.returncode, 1)
        self.assertIn("colliding paths", res_col.stderr)

        reserved_tree = git(
            self.source, "mktree", "-z", payload=b"100644 blob " + blob + b"\tCON.txt\0",
        ).decode("ascii").strip()
        reserved = self.commit_with_raw(reserved_tree, [base], [], b"Reserved name\n")
        res_res = self.run_cli("preflight", tip=reserved)
        self.assertEqual(res_res.returncode, 1)
        self.assertIn("unsupported path", res_res.stderr)

        (self.source / "missing.lfs").write_bytes(
            b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 64 + b"\nsize 42\n"
        )
        commit(self.source, ("A", "a@e.invalid"), ("B", "b@e.invalid"),
               "2024-05-01T00:00:00Z", "2024-05-01T00:00:00Z", "Missing LFS\n")
        res_lfs = self.run_cli("preflight")
        self.assertEqual(res_lfs.returncode, 1)
        self.assertIn("Local Git LFS object", res_lfs.stderr)

    def test_preflight_all_branches_accepts_merges_and_rejects_octopus_and_multi_root(self):
        base = commit_ids(self.source)[-1]
        tree = git(self.source, "rev-parse", "HEAD^{tree}").decode("ascii").strip()
        side = self.commit_with_raw(tree, [base], [], b"Side\n")
        main_next = self.commit_with_raw(tree, [base], [], b"Main\n")
        merge = self.commit_with_raw(tree, [main_next, side], [], b"Merge\n")
        git(self.source, "update-ref", "refs/heads/main", merge)
        git(self.source, "update-ref", "refs/heads/side", side)

        ok = self.run_cli("preflight", "--all-branches")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        payload = json.loads(ok.stdout)
        self.assertEqual(payload["branches"], {"main": merge, "side": side})
        self.assertIn(side, payload["commits"])
        self.assertIn(merge, payload["commits"])

        octopus = self.commit_with_raw(tree, [merge, main_next, side], [], b"Octopus\n")
        git(self.source, "update-ref", "refs/heads/octo", octopus)
        bad_octo = self.run_cli("preflight", "--all-branches")
        self.assertEqual(bad_octo.returncode, 1)
        self.assertIn("Octopus merge", bad_octo.stderr)
        git(self.source, "update-ref", "-d", "refs/heads/octo")

        orphan = self.commit_with_raw(tree, [], [], b"Second root\n")
        git(self.source, "update-ref", "refs/heads/orphan", orphan)
        bad_root = self.run_cli("preflight", "--all-branches")
        self.assertEqual(bad_root.returncode, 1)
        self.assertIn("one common Git root", bad_root.stderr)

    def test_preflight_rejects_symlink_submodule_and_file_to_dir_transition(self):
        base = commit_ids(self.source)[-1]
        blob = git(self.source, "rev-parse", "HEAD:stable.txt").strip()

        sym_tree = git(self.source, "mktree", "-z", payload=b"120000 blob " + blob + b"\tlink.txt\0").decode("ascii").strip()
        sym = self.commit_with_raw(sym_tree, [base], [], b"Symlink\n")
        res_sym = self.run_cli("preflight", tip=sym)
        self.assertEqual(res_sym.returncode, 1)
        self.assertIn("120000 blob", res_sym.stderr)

        sub_tree = git(
            self.source, "mktree", "-z", payload=b"160000 commit " + b"1" * 40 + b"\tsubmod\0",
        ).decode("ascii").strip()
        sub = self.commit_with_raw(sub_tree, [base], [], b"Submodule\n")
        res_sub = self.run_cli("preflight", tip=sub)
        self.assertEqual(res_sub.returncode, 1)
        self.assertIn("160000 commit", res_sub.stderr)

        (self.source / "stable.txt").unlink()
        (self.source / "stable.txt").mkdir()
        (self.source / "stable.txt" / "nested.txt").write_bytes(b"nested\n")
        commit(self.source, ("A", "a@e.invalid"), ("B", "b@e.invalid"),
               "2024-05-01T00:00:00Z", "2024-05-01T00:00:00Z", "File to directory\n")
        res_dir = self.run_cli("preflight")
        self.assertEqual(res_dir.returncode, 1)
        self.assertIn("between a directory and a file", res_dir.stderr)


@unittest.skipUnless(LORE_CLI and SDK_AVAILABLE, "Requires pinned Lore SDK and GIT2LORE_LORE_CLI")
class LoreAdversarialTest(AdversarialAuditTestBase):
    def lore(self, *command):
        result = subprocess.run(
            [LORE_CLI, "--offline", "--json", "--repository", str(self.output / "lore"), *command],
            capture_output=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def init_empty_repo(self, path, branch="main"):
        path.mkdir()
        git(path, "init", "--quiet", "--template=", f"--initial-branch={branch}", "--object-format=sha1")

    def test_empty_root_allow_empty_and_delete_all_files(self):
        repo = self.workspace / "empty_commits"
        self.init_empty_repo(repo)
        empty_tree = git(repo, "mktree", payload=b"").decode("ascii").strip()
        c1 = git(repo, "commit-tree", empty_tree, "-m", "Empty root",
                 identity={"GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@e.invalid",
                           "GIT_COMMITTER_NAME": "B", "GIT_COMMITTER_EMAIL": "b@e.invalid",
                           "GIT_AUTHOR_DATE": "2024-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2024-01-01T00:00:00Z"}).decode("ascii").strip()
        git(repo, "update-ref", "refs/heads/main", c1)
        git(repo, "read-tree", "--reset", "-u", c1)
        (repo / "only.txt").write_bytes(b"hello")
        commit(repo, ("A", "a@e.invalid"), ("B", "b@e.invalid"),
               "2024-01-02T00:00:00Z", "2024-01-02T00:00:00Z", "Add only\n")
        git(repo, "commit", "--allow-empty", "-m", "Empty middle",
            identity={"GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@e.invalid",
                      "GIT_COMMITTER_NAME": "B", "GIT_COMMITTER_EMAIL": "b@e.invalid",
                      "GIT_AUTHOR_DATE": "2024-01-03T00:00:00Z", "GIT_COMMITTER_DATE": "2024-01-03T00:00:00Z"})
        (repo / "only.txt").unlink()
        commit(repo, ("A", "a@e.invalid"), ("B", "b@e.invalid"),
               "2024-01-04T00:00:00Z", "2024-01-04T00:00:00Z", "Delete all\n")
        before = directory_fingerprint(repo)

        mig = self.run_cli("migrate", "--output", str(self.output), source=repo)
        self.assertEqual(mig.returncode, 0, mig.stderr)
        ver = self.run_cli("verify", "--output", str(self.output), "--lore", LORE_CLI, source=repo)
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertEqual(len(json.loads(ver.stdout)["revisions"]), 4)
        self.assertEqual(directory_fingerprint(repo), before)

    def test_commit_message_variants_and_trailing_space_author_and_mailmap(self):
        tree = git(self.source, "rev-parse", "HEAD^{tree}").decode("ascii").strip()
        (self.source / ".mailmap").write_text("Mapped <mapped@example.invalid> <alice@example.com>\n", encoding="utf-8")
        git(self.source, "add", ".mailmap")
        mailmap_tree = git(self.source, "write-tree").decode("ascii").strip()
        git(self.source, "config", "log.mailmap", "true")

        parent = commit_ids(self.source)[-1]
        variants = [
            (tree, b"No trailing newline", "Alice <alice@example.com> 1704067200 +0000", "Bob <b@b.invalid> 1704067200 +0000"),
            (tree, b"Two newlines\n\n", "Alice  <a@b.invalid> 1704067200 +0000", "Bob <b@b.invalid> 1704067200 +0000"),
            (tree, b"Line 1\r\nLine 2\r\n", "Alice  Mid <a@b.invalid> 1704067200 +0000", "Bob  <b@b.invalid> 1704067200 +0000"),
            (tree, b"", "Alice <> 0 +0000", "Bob <> 1704067200 +0000"),
            (mailmap_tree, b"Mailmap present\n", "Alice <alice@example.com> 1704067200 +0000", "Bob <b@b.invalid> 1704067200 +0000"),
        ]
        for vtree, msg, author, committer in variants:
            parent = self.commit_with_raw(vtree, [parent], [], msg, author=author, committer=committer)
        git(self.source, "update-ref", "refs/heads/main", parent)

        mig = self.run_cli("migrate", "--output", str(self.output))
        self.assertEqual(mig.returncode, 0, mig.stderr)
        ver = self.run_cli("verify", "--output", str(self.output), "--lore", LORE_CLI)
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertEqual(json.loads(ver.stdout)["status"], "pass")

    def test_master_only_ancestor_branch_back_merge_and_dash_names(self):
        repo = self.workspace / "master_graph"
        self.init_empty_repo(repo, branch="master")
        (repo / "-flag.txt").write_bytes(b"dash")
        git(repo, "add", "--", "-flag.txt")
        git(repo, "commit", "-m", "Root with dash file",
            identity={"GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@e.invalid",
                      "GIT_COMMITTER_NAME": "B", "GIT_COMMITTER_EMAIL": "b@e.invalid",
                      "GIT_AUTHOR_DATE": "2024-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2024-01-01T00:00:00Z"})
        root = git(repo, "rev-parse", "HEAD").decode("ascii").strip()
        git(repo, "branch", "release", root)
        git(repo, "update-ref", "refs/heads/-weird", root)
        git(repo, "checkout", "-q", "-b", "case-alt")
        (repo / "readme.txt").write_bytes(b"lower")
        commit(repo, ("A", "a@e.invalid"), ("B", "b@e.invalid"),
               "2024-01-02T00:00:00Z", "2024-01-02T00:00:00Z", "Case-alt lowercase\n")
        git(repo, "checkout", "-q", "-b", "feat", root)
        (repo / "feat.txt").write_bytes(b"feat")
        commit(repo, ("A", "a@e.invalid"), ("B", "b@e.invalid"),
               "2024-01-02T00:00:00Z", "2024-01-02T00:00:00Z", "Feat branch\n")
        git(repo, "checkout", "-q", "master")
        (repo / "Readme.txt").write_bytes(b"upper")
        commit(repo, ("A", "a@e.invalid"), ("B", "b@e.invalid"),
               "2024-01-03T00:00:00Z", "2024-01-03T00:00:00Z", "Master uppercase\n")
        master_tip = git(repo, "rev-parse", "HEAD").decode("ascii").strip()
        feat_tip = git(repo, "rev-parse", "feat").decode("ascii").strip()
        (repo / "feat.txt").write_bytes(b"feat")
        git(repo, "add", "feat.txt")
        merged_tree = git(repo, "write-tree").decode("ascii").strip()
        merged = git(repo, "commit-tree", merged_tree, "-p", master_tip, "-p", feat_tip, "-m", "Merge feat",
                     identity={"GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@e.invalid",
                               "GIT_COMMITTER_NAME": "B", "GIT_COMMITTER_EMAIL": "b@e.invalid",
                               "GIT_AUTHOR_DATE": "2024-01-04T00:00:00Z", "GIT_COMMITTER_DATE": "2024-01-04T00:00:00Z"}).decode("ascii").strip()
        git(repo, "update-ref", "refs/heads/master", merged)
        back = git(repo, "commit-tree", merged_tree, "-p", feat_tip, "-p", merged, "-m", "Back-merge master",
                   identity={"GIT_AUTHOR_NAME": "A", "GIT_AUTHOR_EMAIL": "a@e.invalid",
                             "GIT_COMMITTER_NAME": "B", "GIT_COMMITTER_EMAIL": "b@e.invalid",
                             "GIT_AUTHOR_DATE": "2024-01-05T00:00:00Z", "GIT_COMMITTER_DATE": "2024-01-05T00:00:00Z"}).decode("ascii").strip()
        git(repo, "update-ref", "refs/heads/feat", back)
        before = directory_fingerprint(repo)

        mig = self.run_cli("migrate", "--all-branches", "--output", str(self.output), source=repo, tip="master")
        self.assertEqual(mig.returncode, 0, mig.stderr)
        ver = self.run_cli("verify", "--all-branches", "--output", str(self.output), "--lore", LORE_CLI, source=repo, tip="master")
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertEqual(directory_fingerprint(repo), before)

    def test_linear_verify_rejects_rogue_branch(self):
        mig = self.run_cli("migrate", "--output", str(self.output))
        self.assertEqual(mig.returncode, 0, mig.stderr)
        self.lore("revision", "sync", "main@LATEST")
        self.lore("branch", "create", "rogue-branch")

        ver = self.run_cli("verify", "--output", str(self.output), "--lore", LORE_CLI)
        self.assertEqual(ver.returncode, 1)
        report = json.loads(ver.stdout)
        self.assertEqual(report["status"], "fail")
        self.assertIn("expected linear main branch", report["errors"][0])

    def test_graph_verify_rejects_rogue_commit_on_internal_branch(self):
        base = commit_ids(self.source)[-1]
        tree = git(self.source, "rev-parse", "HEAD^{tree}").decode("ascii").strip()
        side = self.commit_with_raw(tree, [base], [], b"Deleted side\n")
        merge = self.commit_with_raw(tree, [base, side], [], b"Merge deleted side\n")
        git(self.source, "update-ref", "refs/heads/main", merge)

        mig = self.run_cli("migrate", "--all-branches", "--output", str(self.output))
        self.assertEqual(mig.returncode, 0, mig.stderr)
        mapping = json.loads(mig.stdout)
        internal_entry = next(entry for entry in mapping["revisions"] if entry["branch"].startswith("git2lore-"))

        tamper_script = """
import sys
from pathlib import Path
from types import SimpleNamespace
from lore import Lore
from lore.types.args import LoreBranchInfoArgs, LoreGlobalArgs
from lore.types.enums import LoreEventTag
from git2lore.lore_cli import cli_events, event_data
from git2lore.lore_writer import commit_tree, flush_store, load_tree, one_event, open_store

lore_dir = Path(sys.argv[1])
settings = LoreGlobalArgs(repository_path=str(lore_dir), offline=True, no_gc=True, sync_data=True)
try:
    br = one_event(Lore.branch_info(settings, LoreBranchInfoArgs(branch=sys.argv[2])), LoreEventTag.BRANCH_INFO)
    status = cli_events(Path(sys.argv[3]), lore_dir, "repository", "status")
    repo_id = bytes.fromhex(event_data(status, "repositoryStatusRevision")[0]["repository"])
    repo_obj = SimpleNamespace(id=repo_id, path=str(lore_dir))
    with open_store(settings, repo_obj) as store, load_tree(settings, store, repo_obj, bytes.fromhex(sys.argv[4])) as open_tree:
        commit_tree(settings, open_tree, {"message": "rogue\\n", "timestamp": 1704067200000}, br.id)
        flush_store(settings, store)
finally:
    Lore.shutdown()
"""
        tamper = subprocess.run(
            [sys.executable, "-B", "-c", tamper_script,
             str(self.output / "lore"), internal_entry["branch"], LORE_CLI, internal_entry["lore"]],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(tamper.returncode, 0, tamper.stderr)

        ver = self.run_cli("verify", "--all-branches", "--output", str(self.output), "--lore", LORE_CLI)
        self.assertEqual(ver.returncode, 1)
        self.assertEqual(json.loads(ver.stdout)["status"], "fail")

    def test_verify_rejects_extra_metadata_key(self):
        commits = commit_ids(self.source)
        self.output.mkdir()
        write_script = """
import json, sys
from pathlib import Path
from experiments.phase0.git_fixture import git
from git2lore.git_source import read_metadata, read_snapshot
from git2lore.lore_writer import write_revisions

source, output = Path(sys.argv[1]), Path(sys.argv[2])
commits = sys.argv[3:]
revisions = [(read_snapshot(source, cid), read_metadata(source, cid)) for cid in commits]
revisions[0][1]["bogus-key"] = "bogus-val"
hashes = write_revisions(output / "lore", revisions, read_payload=lambda blob: git(source, "cat-file", "blob", blob.oid))
(output / "mapping.json").write_text(json.dumps({
    "format": 1, "tip": commits[-1],
    "revisions": [{"git": c, "lore": h} for c, h in zip(commits, hashes, strict=True)],
}), encoding="utf-8")
"""
        writer = subprocess.run(
            [sys.executable, "-B", "-c", write_script, str(self.source), str(self.output), *commits],
            cwd=ROOT, capture_output=True, encoding="utf-8", timeout=60,
        )
        self.assertEqual(writer.returncode, 0, writer.stderr)

        ver = self.run_cli("verify", "--output", str(self.output), "--lore", LORE_CLI)
        self.assertEqual(ver.returncode, 1)
        report = json.loads(ver.stdout)
        self.assertIn("bogus-key", report["revisions"][0]["metadata_mismatches"])

    def test_verify_and_resume_reject_symlink_inside_lore_store(self):
        mig = self.run_cli("migrate", "--output", str(self.output))
        self.assertEqual(mig.returncode, 0, mig.stderr)
        target = self.workspace / "outside-secret.txt"
        target.write_text("secret", encoding="utf-8")
        link_path = self.output / "lore" / ".lore" / "nested-link"
        try:
            link_path.symlink_to(target)
        except OSError as error:
            self.skipTest(f"Cannot create a symlink in this environment: {error}")

        ver = self.run_cli("verify", "--output", str(self.output), "--lore", LORE_CLI)
        self.assertEqual(ver.returncode, 1)
        self.assertIn("Refusing linked Lore store entry", json.loads(ver.stdout)["errors"][0])

        res = self.run_cli("migrate", "--resume", "--output", str(self.output), "--lore", LORE_CLI)
        self.assertEqual(res.returncode, 1)
        self.assertIn("Refusing linked Lore store entry", res.stderr)

    def test_hawser_zero_byte_lfs_absolute_storage_and_root_containment(self):
        abs_lfs = self.workspace / "abs_lfs_cache"
        git(self.source, "config", "lfs.storage", str(abs_lfs))
        zero_sha = hashlib.sha256(b"").hexdigest()
        (self.source / "empty.lfs").write_text(
            f"version https://hawser.github.com/spec/v1\noid sha256:{zero_sha}\nsize 0\n",
            encoding="ascii", newline="\n",
        )
        commit(self.source, ("A", "a@e.invalid"), ("B", "b@e.invalid"),
               "2024-05-01T00:00:00Z", "2024-05-01T00:00:00Z", "Hawser 0-byte LFS\n")
        obj = abs_lfs / "objects" / zero_sha[:2] / zero_sha[2:4] / zero_sha
        obj.parent.mkdir(parents=True)
        obj.write_bytes(b"")
        before = directory_fingerprint(self.source)

        inside_root = abs_lfs / "nested_out"
        blocked = self.run_cli("migrate", "--output", str(inside_root))
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("outside the source Git LFS cache", blocked.stderr)
        self.assertFalse(inside_root.exists())

        mig = self.run_cli("migrate", "--output", str(self.output))
        self.assertEqual(mig.returncode, 0, mig.stderr)
        ver = self.run_cli("verify", "--output", str(self.output), "--lore", LORE_CLI)
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertEqual(json.loads(ver.stdout)["lfs_objects_checked"], 1)
        self.assertEqual(directory_fingerprint(self.source), before)

    def test_linked_worktree_source_and_output_containment(self):
        wt = self.workspace / "linked_wt"
        git(self.source, "worktree", "add", "-b", "wt-branch", str(wt))
        (wt / "wt.txt").write_bytes(b"from worktree")
        commit(wt, ("A", "a@e.invalid"), ("B", "b@e.invalid"),
               "2024-05-01T00:00:00Z", "2024-05-01T00:00:00Z", "Worktree commit\n")
        before_main = directory_fingerprint(self.source)
        before_wt = directory_fingerprint(wt)

        nested_in_main = self.source / "nested_from_wt"
        blocked = self.run_cli("migrate", "--all-branches", "--exclude-other-refs",
                               "--output", str(nested_in_main), source=wt, tip="wt-branch")
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("outside the source repository", blocked.stderr)

        mig = self.run_cli("migrate", "--all-branches", "--exclude-other-refs",
                           "--output", str(self.output), source=wt, tip="wt-branch")
        self.assertEqual(mig.returncode, 0, mig.stderr)
        ver = self.run_cli("verify", "--all-branches", "--exclude-other-refs",
                           "--output", str(self.output), "--lore", LORE_CLI, source=wt, tip="wt-branch")
        self.assertEqual(ver.returncode, 0, ver.stdout + ver.stderr)
        self.assertEqual(directory_fingerprint(self.source), before_main)
        self.assertEqual(directory_fingerprint(wt), before_wt)

    def test_resume_fails_cleanly_when_lore_dir_lacks_store(self):
        pf = self.run_cli("preflight")
        self.assertEqual(pf.returncode, 0, pf.stderr)
        plan = json.loads(pf.stdout)
        self.output.mkdir()
        (self.output / "lore").mkdir()
        (self.output / "plan.json").write_text(json.dumps({
            "format": 1, "lore_build": "0.16.0+3224", "all_branches": False,
            "tip": plan["tip"], "branches": {"main": plan["tip"]},
            "commits": plan["commits"], "lfs": {},
        }), encoding="utf-8")

        res = self.run_cli("migrate", "--resume", "--output", str(self.output), "--lore", LORE_CLI)
        self.assertEqual(res.returncode, 1)
        self.assertIn("Incomplete or damaged Lore store", res.stderr)
        self.assertNotIn("WinError", res.stderr)

    def test_resume_succeeds_before_lore_dir_and_before_alias_creation(self):
        # Case A: plan.json exists, lore/ was not created yet
        pf = self.run_cli("preflight")
        plan = json.loads(pf.stdout)
        out_a = self.workspace / "out_a"
        out_a.mkdir()
        (out_a / "plan.json").write_text(json.dumps({
            "format": 1, "lore_build": "0.16.0+3224", "all_branches": False,
            "tip": plan["tip"], "branches": {"main": plan["tip"]},
            "commits": plan["commits"], "lfs": {},
        }), encoding="utf-8")
        res_a = self.run_cli("migrate", "--resume", "--output", str(out_a), "--lore", LORE_CLI)
        self.assertEqual(res_a.returncode, 0, res_a.stderr)
        ver_a = self.run_cli("verify", "--output", str(out_a), "--lore", LORE_CLI)
        self.assertEqual(ver_a.returncode, 0, ver_a.stdout + ver_a.stderr)

        # Case B: interrupted after all commits flushed, before alias branch created
        git(self.source, "branch", "alias1")
        out_b = self.workspace / "out_b"
        script = """
import os, sys
from pathlib import Path
from git2lore import lore_writer
from git2lore.migrate import migrate
orig = lore_writer.flush_store
count = 0
def stop(settings, store):
    global count
    orig(settings, store)
    count += 1
    if count == 3:
        os._exit(84)
lore_writer.flush_store = stop
migrate(Path(sys.argv[1]), 'main', Path(sys.argv[2]), all_branches=True)
"""
        stopped = subprocess.run([sys.executable, "-B", "-c", script, str(self.source), str(out_b)],
                                 cwd=ROOT, capture_output=True, encoding="utf-8", timeout=90)
        self.assertEqual(stopped.returncode, 84, stopped.stderr)
        res_b = self.run_cli("migrate", "--all-branches", "--resume", "--output", str(out_b), "--lore", LORE_CLI)
        self.assertEqual(res_b.returncode, 0, res_b.stderr)
        ver_b = self.run_cli("verify", "--all-branches", "--output", str(out_b), "--lore", LORE_CLI)
        self.assertEqual(ver_b.returncode, 0, ver_b.stdout + ver_b.stderr)
