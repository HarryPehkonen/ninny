"""`ninny verify <run>`: rebuild a handback from its start and run the acceptance command on it.

Hand-built task directories and run directories, plus two runs made by `cli.main` with the stub
client, so the verifier is exercised on the record the harness actually writes. No network, no
model. The patches are produced by the same functions a run uses (`write_diff`, and
`write_worktree_diff` for a repository), because a verifier that only accepted hand-written patches
would prove nothing about the ones it will be pointed at.
"""

import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from ninny import cli
from ninny.artifacts import tree_digest, write_diff
from ninny.cli import stage_worktree, write_worktree_diff
from ninny.verify import EXIT_CANNOT, EXIT_FAILED, EXIT_VERIFIED, verify_run
from tests.test_repo_mode import a_repo
from tests.test_run_end_to_end import REPO, StubClient, StubPricing

GOOD_ORACLE = 'grep -qx "value = 1" "$NINNY_TREE/src/thing.py"'


def a_task(root: Path, oracle_cmd: str | None = GOOD_ORACLE) -> Path:
    """A task whose starting tree holds `value = 0` and whose oracle wants `value = 1`."""
    task = root / "task"
    (task / "tree" / "src").mkdir(parents=True)
    (task / "tree" / "src" / "thing.py").write_text("value = 0\n")
    (task / "oracle").mkdir()
    (task / "oracle" / "README").write_text("the oracle is the command; nothing to read\n")
    (task / "SPEC.md").write_text("set value to 1\n")
    lines = ['name = "thing"', 'tree = "tree"', 'oracle = "oracle"', 'test_cmd = "true"']
    if oracle_cmd is not None:
        lines.append(f"oracle_cmd = {json.dumps(oracle_cmd)}")
    (task / "task.toml").write_text("\n".join(lines) + "\n")
    return task


def a_run(root: Path, task: Path, content: str = "value = 1\n", **run_overrides) -> Path:
    """A run directory as `cmd_run` leaves one: a tree, its patch, and a trajectory naming both."""
    run_dir = root / "runs" / "arm"
    shutil.copytree(task / "tree", run_dir / "tree")
    (run_dir / "tree" / "src" / "thing.py").write_text(content)
    write_diff(task / "tree", run_dir / "tree", run_dir / "diff.patch")
    run = {
        "task": "thing",
        "task_root": str(task),
        "tree_sha256": tree_digest(task / "tree"),
        "base_sha": "",
        "handback_tree_sha256": tree_digest(run_dir / "tree"),
        "test_cmd": "true",
    }
    run.update(run_overrides)
    (run_dir / "trajectory.json").write_text(json.dumps({"run": run}))
    return run_dir


def quietly(function, *args, **kwargs):
    """Call `function` with stdout and stderr captured; the NO SANDBOX warning is expected."""
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        value = function(*args, **kwargs)
    return value, out.getvalue(), err.getvalue()


class VerifyATaskRun(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.scratch = self.root / "scratch"

    def verify(self, run_dir: Path, **kwargs):
        kwargs.setdefault("sandbox", "none")  # the suite must not depend on bwrap being installed
        result, _, err = quietly(verify_run, run_dir, out=self.scratch, **kwargs)
        return result, err

    def test_a_good_patch_verifies(self):
        run_dir = a_run(self.root, a_task(self.root))
        result, err = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_VERIFIED, result.reasons)
        self.assertTrue(result.verified)
        self.assertEqual(result.command_exit, 0)
        self.assertEqual(result.rebuilt_tree_sha256, result.expected_tree_sha256)
        self.assertIn("NO SANDBOX", err, "running a model's patch on the host is said out loud")
        record = json.loads((run_dir / "verify.json").read_text())
        self.assertIs(record["verified"], True)
        self.assertEqual(record["exit"], 0)
        for key in ("reasons", "expected_tree_sha256", "rebuilt_tree_sha256", "command",
                    "command_exit", "duration_s", "verified_at", "timeout"):
            self.assertIn(key, record)
        self.assertEqual(record["patch_sha256"],
                         hashlib.sha256((run_dir / "diff.patch").read_bytes()).hexdigest(),
                         "the record names the patch it verified, so a later swap reads as stale")
        self.assertTrue((run_dir / "verify.log").is_file())

    def test_a_patch_that_does_not_reproduce_the_handback_fails_and_runs_nothing(self):
        marker = self.root / "acceptance-ran"
        task = a_task(self.root, oracle_cmd=f"touch {marker}; {GOOD_ORACLE}")
        run_dir = a_run(self.root, task, handback_tree_sha256="0123456789abcdef")
        result, _ = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_FAILED)
        self.assertIn("rebuilt tree does not match", "; ".join(result.reasons))
        self.assertIn("0123456789abcdef", "; ".join(result.reasons))
        self.assertIn(result.rebuilt_tree_sha256, "; ".join(result.reasons))
        self.assertFalse(marker.exists(), "the acceptance command ran on a tree that is not the handback")
        self.assertIsNone(result.command_exit)

    def test_a_tampered_patch_is_caught_by_the_hash(self):
        run_dir = a_run(self.root, a_task(self.root))
        patch = run_dir / "diff.patch"
        patch.write_text(patch.read_text().replace("+value = 1", "+value = 2"))
        result, _ = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_FAILED)
        self.assertIn("rebuilt tree does not match", "; ".join(result.reasons))

    def test_a_patch_that_does_not_apply_fails(self):
        run_dir = a_run(self.root, a_task(self.root))
        (run_dir / "diff.patch").write_text(
            "--- a/src/thing.py\n+++ b/src/thing.py\n@@ -1 +1 @@\n-value = 7\n+value = 1\n")
        result, _ = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_FAILED)
        self.assertIn("patch does not apply", result.reasons)

    def test_a_failing_acceptance_command_fails(self):
        task = a_task(self.root, oracle_cmd="exit 1")
        run_dir = a_run(self.root, task)
        result, _ = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_FAILED)
        self.assertEqual(result.command_exit, 1)
        self.assertFalse(result.verified)

    def test_a_missing_trajectory_cannot_be_verified(self):
        run_dir = a_run(self.root, a_task(self.root))
        (run_dir / "trajectory.json").unlink()
        result, _ = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn("no trajectory.json", result.reasons)

    def test_a_task_without_an_oracle_cannot_be_verified(self):
        run_dir = a_run(self.root, a_task(self.root, oracle_cmd=None))
        result, _ = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn("task declares no oracle_cmd", result.reasons)

    def test_a_record_without_the_handback_digest_cannot_be_verified(self):
        run_dir = a_run(self.root, a_task(self.root), handback_tree_sha256="")
        result, _ = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn("record has no handback_tree_sha256", result.reasons)

    def test_a_missing_patch_cannot_be_verified(self):
        run_dir = a_run(self.root, a_task(self.root))
        (run_dir / "diff.patch").unlink()
        result, _ = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn("no diff.patch", result.reasons)

    def test_a_starting_tree_edited_since_the_run_is_not_blamed_on_the_run(self):
        task = a_task(self.root)
        run_dir = a_run(self.root, task)
        (task / "tree" / "src" / "thing.py").write_text("value = 5\n")
        result, _ = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn("starting tree has changed", "; ".join(result.reasons))

    def test_scratch_inside_the_run_directory_is_refused(self):
        run_dir = a_run(self.root, a_task(self.root))
        result, _, _ = quietly(verify_run, run_dir, out=run_dir / "scratch",
                               sandbox="none")
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn("inside the run directory", "; ".join(result.reasons))
        self.assertFalse((run_dir / "scratch").exists())

    def test_the_scratch_directory_is_removed(self):
        run_dir = a_run(self.root, a_task(self.root))
        self.verify(run_dir)
        self.assertFalse(self.scratch.exists(), "an emptied scratch root is left behind")

    def test_a_scratch_root_holding_other_things_is_kept_and_only_ours_removed(self):
        self.scratch.mkdir()
        (self.scratch / "theirs").write_text("not ours\n")
        self.verify(a_run(self.root, a_task(self.root)))
        self.assertEqual([p.name for p in self.scratch.iterdir()], ["theirs"])

    def test_a_run_that_changed_nothing_still_rebuilds(self):
        """`(no changes)` is what a run that changed nothing leaves, and it is not a patch."""
        run_dir = a_run(self.root, a_task(self.root, oracle_cmd="true"), content="value = 0\n")
        self.assertEqual((run_dir / "diff.patch").read_text(), "(no changes)\n")
        result, _ = self.verify(run_dir)
        self.assertEqual(result.exit_code, EXIT_VERIFIED, result.reasons)

    def test_a_hanging_acceptance_command_is_cut_off(self):
        run_dir = a_run(self.root, a_task(self.root, oracle_cmd="sleep 30"))
        result, _ = self.verify(run_dir, timeout=1)
        self.assertEqual(result.exit_code, EXIT_FAILED)
        self.assertIn("timed out after 1s", "; ".join(result.reasons))


class VerifyARepositoryRun(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = a_repo(self.root / "myapp")

    def worktrees(self) -> list[str]:
        listing = subprocess.run(["git", "-C", str(self.repo), "worktree", "list", "--porcelain"],
                                 capture_output=True, text=True, check=True).stdout
        return [line for line in listing.splitlines() if line.startswith("worktree ")]

    def a_repo_run(self, test_cmd: str) -> Path:
        run_dir = self.root / "runs" / "arm"
        base = stage_worktree(self.repo, run_dir / "tree")
        (run_dir / "tree" / "app.py").write_text("print('changed')\n")
        write_worktree_diff(run_dir / "tree", base, run_dir / "diff.patch")
        run = {"task": "myapp", "task_root": str(self.repo), "base_sha": base,
               "handback_tree_sha256": tree_digest(run_dir / "tree"), "test_cmd": test_cmd}
        (run_dir / "trajectory.json").write_text(json.dumps({"run": run}))
        return run_dir

    def test_a_good_repository_patch_verifies_and_leaves_no_worktree_behind(self):
        run_dir = self.a_repo_run("grep -q changed app.py")
        before = self.worktrees()
        result, _, err = quietly(verify_run, run_dir, out=self.root / "scratch",
                                 sandbox="none")
        self.assertEqual(result.exit_code, EXIT_VERIFIED, result.reasons)
        self.assertEqual(result.command_exit, 0)
        self.assertIn("NO SANDBOX", err)
        self.assertEqual(self.worktrees(), before, "the verifier's worktree is still registered")

    def test_a_failing_test_command_fails(self):
        run_dir = self.a_repo_run("exit 1")
        result, _, _ = quietly(verify_run, run_dir, out=self.root / "scratch",
                               sandbox="none")
        self.assertEqual(result.exit_code, EXIT_FAILED)
        self.assertEqual(result.command_exit, 1)

    def test_a_missing_base_commit_cannot_be_verified(self):
        run_dir = self.a_repo_run("true")
        record = json.loads((run_dir / "trajectory.json").read_text())
        for name, task_root, base in (
            ("commit gone", str(self.repo), "f" * 40),
            ("not a repository", str(self.root / "nowhere"), record["run"]["base_sha"]),
        ):
            with self.subTest(name):
                record["run"].update(task_root=task_root, base_sha=base)
                (run_dir / "trajectory.json").write_text(json.dumps(record))
                result, _, _ = quietly(verify_run, run_dir, out=self.root / "scratch",
                                       sandbox="none")
                self.assertEqual(result.exit_code, EXIT_CANNOT)
                self.assertIn("base commit unavailable", "; ".join(result.reasons))


class TheCommandOnARealRecord(unittest.TestCase):
    """The record `cmd_run` writes, fed straight to `ninny verify`."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {"NINNY_LOG_DIR": str(self.root / "logs")})
        env.start()
        self.addCleanup(env.stop)

    def main(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(cli, "ModelClient", StubClient), \
                mock.patch.object(cli, "Pricing", StubPricing), \
                redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def test_a_repository_run_that_passes_its_command_verifies(self):
        repo = a_repo(self.root / "myapp")
        self.main("run", "--repo", str(repo), "--prompt", "p", "--test-cmd", "true",
                  "--model", "stub/model", "--sandbox", "none", "--steps", "2",
                  "--out", str(self.root / "runs"), "--name", "arm")
        code, out = self.main("verify", str(self.root / "runs" / "myapp" / "arm"),
                              "--out", str(self.root / "scratch"), "--sandbox", "none")
        self.assertEqual(code, 0, out)
        self.assertIn("verified: patch applies, tree hash matches, acceptance exit 0", out)
        last = json.loads(out.strip().splitlines()[-1])
        self.assertEqual(set(last), {"verified", "exit", "rebuilt_tree_sha256", "reasons"})
        self.assertIs(last["verified"], True)

    def test_a_task_run_whose_tree_the_oracle_rejects_is_not_verified(self):
        """The stub submits the starting tree, which every task's oracle is proved to reject."""
        self.main("run", "--task", str(REPO / "tasks" / "roman"), "--model", "stub/model",
                  "--sandbox", "none", "--steps", "2", "--out", str(self.root / "runs"),
                  "--name", "arm")
        code, out = self.main("verify", str(self.root / "runs" / "roman" / "arm"),
                              "--out", str(self.root / "scratch"), "--sandbox", "none")
        self.assertEqual(code, 1, out)
        self.assertIn("tree: rebuilt", out)
        self.assertIn("matches the handback", out)
        self.assertIn("not verified: acceptance command exited", out)


if __name__ == "__main__":
    unittest.main()
