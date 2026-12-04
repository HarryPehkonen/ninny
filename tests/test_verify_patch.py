"""`ninny verify-patch`: a patch Ninny did not produce, applied to a named base and run through a gate.

A real temporary repository with one commit, and a patch written by `git diff` the way another agent
would write it. Every case runs with `sandbox="none"` (or a bwrap that is not there), so the suite
does not depend on bubblewrap being installed.
"""

import hashlib
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from ninny import cli
from ninny.artifacts import tree_digest
from ninny.verify_patch import EXIT_CANNOT, EXIT_FAILED, EXIT_VERIFIED, verify_patch

GOOD_CMD = 'grep -qx "value = 1" thing.py'


def git(repo: Path, *argv: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True,
                          text=True).stdout


def a_repo(directory: Path) -> tuple[Path, str]:
    """A repository with one commit holding `thing.py` = `value = 0`, and that commit's sha."""
    directory.mkdir(parents=True)
    git(directory, "init", "-q", "-b", "main", ".")
    (directory / "thing.py").write_text("value = 0\n")
    git(directory, "add", "-A")
    git(directory, "-c", "user.email=p@x", "-c", "user.name=probe", "commit", "-q", "-m", "one")
    return directory, git(directory, "rev-parse", "HEAD").strip()


def worktrees(repo: Path) -> list[str]:
    return [line for line in git(repo, "worktree", "list", "--porcelain").splitlines()
            if line.startswith("worktree ")]


def quietly(function, *args, **kwargs):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        value = function(*args, **kwargs)
    return value, out.getvalue(), err.getvalue()


class VerifyAPatch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo, self.base = a_repo(self.root / "repo")
        # The change another agent made, captured as a patch, then undone: the repository is
        # back at its base, and only the patch carries the work.
        (self.repo / "thing.py").write_text("value = 1\n")
        self.fixed_digest = tree_digest(self.repo)
        self.patches = self.root / "patches"
        self.patches.mkdir()
        self.patch = self.patches / "fix.diff"
        self.patch.write_text(git(self.repo, "diff"))
        git(self.repo, "checkout", "--", "thing.py")
        self.scratch = self.root / "scratch"

    def verify(self, test_cmd: str = GOOD_CMD, **kwargs):
        kwargs.setdefault("sandbox", "none")
        kwargs.setdefault("out", self.scratch)
        result, _, err = quietly(verify_patch, self.repo, kwargs.pop("base", self.base),
                                 kwargs.pop("patch", self.patch), test_cmd, **kwargs)
        return result, err

    def record(self) -> dict:
        return json.loads((self.patches / "fix.diff.verify.json").read_text())

    def test_a_good_patch_verifies_and_leaves_no_worktree(self):
        result, err = self.verify()
        self.assertEqual(result.exit_code, EXIT_VERIFIED, result.reasons)
        self.assertTrue(result.verified)
        self.assertEqual(result.command_exit, 0)
        self.assertEqual(result.base_sha, self.base)
        self.assertEqual(result.tree_sha256, self.fixed_digest)
        self.assertIn("NO SANDBOX", err)
        record = self.record()
        self.assertEqual(record["kind"], "patch")
        self.assertIs(record["verified"], True)
        self.assertEqual(record["exit"], 0)
        self.assertEqual(record["command_exit"], 0)
        self.assertEqual(record["sandbox"], "none")
        self.assertEqual(record["patch_sha256"],
                         hashlib.sha256(self.patch.read_bytes()).hexdigest())
        for key in ("repo", "base_sha", "tree_sha256", "command", "reasons", "verified_at",
                    "timeout", "record", "duration_s"):
            self.assertIn(key, record)
        self.assertTrue((self.patches / "fix.diff.verify.log").is_file())
        self.assertEqual(len(worktrees(self.repo)), 1, "the scratch worktree is still registered")
        self.assertFalse(self.scratch.exists(), "an emptied scratch root is left behind")
        self.assertEqual((self.repo / "thing.py").read_text(), "value = 0\n",
                         "the repository's own working tree was touched")

    def test_a_failing_command_fails(self):
        result, _ = self.verify(test_cmd="exit 3")
        self.assertEqual(result.exit_code, EXIT_FAILED)
        self.assertEqual(result.command_exit, 3)
        self.assertFalse(self.record()["verified"])
        self.assertEqual(len(worktrees(self.repo)), 1)

    def test_a_patch_that_does_not_apply_fails(self):
        self.patch.write_text(self.patch.read_text().replace("-value = 0", "-value = 7"))
        marker = self.root / "ran"
        result, _ = self.verify(test_cmd=f"touch {marker}")
        self.assertEqual(result.exit_code, EXIT_FAILED)
        self.assertIn("patch does not apply", result.reasons)
        self.assertFalse(marker.exists(), "the command ran on a tree the patch never reached")
        self.assertEqual(len(worktrees(self.repo)), 1)
        self.assertFalse(any("\n" in stage for stage in result.stages),
                         "a stage must be one line; the appliers' stderr spans several")

    def test_a_missing_base_cannot_be_verified_and_adds_no_worktree(self):
        result, _ = self.verify(base="0" * 40)
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn(f"base commit unavailable: {'0' * 40}", result.reasons)
        self.assertEqual(len(worktrees(self.repo)), 1)
        self.assertEqual(self.record()["exit"], EXIT_CANNOT, "an exit 2 still leaves a record")

    def test_a_directory_that_is_not_a_repository_cannot_be_verified(self):
        plain = self.root / "plain"
        plain.mkdir()
        result, _, _ = quietly(verify_patch, plain, self.base, self.patch, GOOD_CMD,
                               sandbox="none", out=self.scratch)
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn(f"not a git repository: {plain.resolve()}", result.reasons)

    def test_expect_tree_mismatch_fails_and_a_match_passes(self):
        marker = self.root / "ran"
        result, _ = self.verify(test_cmd=f"touch {marker}", expect_tree="0123456789abcdef")
        self.assertEqual(result.exit_code, EXIT_FAILED)
        self.assertIn("rebuilt tree does not match --expect-tree", result.reasons)
        self.assertFalse(marker.exists(), "the command ran on a tree that is not the one expected")
        result, _ = self.verify(expect_tree=self.fixed_digest)
        self.assertEqual(result.exit_code, EXIT_VERIFIED, result.reasons)
        self.assertEqual(self.record()["expected_tree_sha256"], self.fixed_digest)

    def test_a_requested_bwrap_that_is_not_there_runs_nothing(self):
        marker = self.root / "ran"
        result, err = self.verify(test_cmd=f"touch {marker}", sandbox="bwrap",
                                  bwrap_path="/nonexistent/bwrap")
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn("bubblewrap", "; ".join(result.reasons))
        self.assertFalse(marker.exists(), "the command ran without the sandbox that was asked for")
        self.assertIsNone(result.command_exit)
        self.assertNotIn("NO SANDBOX", err, "a refused bwrap fell back to the host")
        self.assertEqual(len(worktrees(self.repo)), 1)
        self.assertEqual(self.record()["exit"], EXIT_CANNOT)

    def test_scratch_inside_the_repository_or_beside_the_patch_is_refused(self):
        for out in (self.repo / "scratch", self.patches / "scratch"):
            with self.subTest(out=out):
                result, _ = self.verify(out=out)
                self.assertEqual(result.exit_code, EXIT_CANNOT)
                self.assertIn("is inside", "; ".join(result.reasons))
                self.assertFalse(out.exists())


class TheDoor(unittest.TestCase):
    def test_help_shows_the_flags(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["verify-patch", "--help"])
        for flag in ("--repo", "--base", "--patch", "--test-cmd", "--expect-tree", "--timeout",
                     "--out", "--sandbox", "--bwrap-path"):
            self.assertIn(flag, out.getvalue())

    def test_ninny_help_lists_it(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(["--help"])
        self.assertIn("verify-patch", out.getvalue())

    def test_the_command_prints_stages_and_ends_with_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, base = a_repo(root / "repo")
            (repo / "thing.py").write_text("value = 1\n")
            (root / "patches").mkdir()
            patch = root / "patches" / "fix.diff"
            patch.write_text(git(repo, "diff"))
            git(repo, "checkout", "--", "thing.py")
            args = cli.build_parser().parse_args(
                ["verify-patch", "--repo", str(repo), "--base", base, "--patch", str(patch),
                 "--test-cmd", GOOD_CMD, "--sandbox", "none", "--out", str(root / "scratch")])
            code, out, _ = quietly(args.func, args)
            self.assertEqual(code, 0)
            lines = out.strip().splitlines()
            final = json.loads(lines[-1])
            self.assertEqual(final["kind"], "patch")
            self.assertIs(final["verified"], True)
            self.assertEqual(final["base_sha"], base)
            self.assertEqual(final["sandbox"], "none")
            self.assertTrue(any(line.startswith("patch: applies") for line in lines))


if __name__ == "__main__":
    unittest.main()
