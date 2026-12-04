"""The record carries what a clean-room verifier needs: the start, and the tree that came back.

`ninny verify` rebuilds a handback by applying `diff.patch` to the starting point and comparing the
result with the tree the run handed back. Neither input was in the record: a repository run's
starting commit lived only in a local variable of `cmd_run`, and the handback tree was never hashed
at all, so a verifier could rebuild a tree but had nothing to compare it with.

Driven through `cli.main` with the stub client from `test_run_end_to_end`: no network, no model.
"""

import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ninny import cli
from ninny.artifacts import tree_digest
from tests.test_repo_mode import a_repo
from tests.test_run_end_to_end import REPO, StubClient, StubPricing


class TheRecordCarriesTheVerifierInputs(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        env = mock.patch.dict(os.environ, {"NINNY_LOG_DIR": str(self.root / "logs")})
        env.start()
        self.addCleanup(env.stop)

    def main(self, *argv: str) -> int:
        with mock.patch.object(cli, "ModelClient", StubClient), \
                mock.patch.object(cli, "Pricing", StubPricing):
            return cli.main(["run", "--model", "stub/model", "--sandbox", "none",
                             "--out", str(self.root / "runs"), "--steps", "3", "--quiet", *argv])

    def run_block(self, run_dir: Path) -> dict:
        return json.loads((run_dir / "trajectory.json").read_text())["run"]

    def test_a_task_run_records_no_base_and_the_handback_digest(self):
        self.assertEqual(self.main("--task", str(REPO / "tasks" / "roman"), "--name", "arm"), 0)
        run_dir = self.root / "runs" / "roman" / "arm"
        run = self.run_block(run_dir)
        self.assertIsInstance(run["base_sha"], str)
        self.assertIsInstance(run["handback_tree_sha256"], str)
        self.assertEqual(run["base_sha"], "", "a task run starts from the task's tree, not a commit")
        self.assertEqual(run["handback_tree_sha256"], tree_digest(run_dir / "tree"))

    def test_result_json_stays_the_verdict_facing_subset(self):
        self.main("--task", str(REPO / "tasks" / "roman"), "--name", "arm")
        result = json.loads((self.root / "runs" / "roman" / "arm" / "result.json").read_text())
        self.assertNotIn("run", result)
        self.assertNotIn("handback_tree_sha256", result)

    def test_a_repository_run_records_the_commit_it_was_staged_at(self):
        repo = a_repo(self.root / "myapp")
        code = self.main("--repo", str(repo), "--prompt", "change nothing", "--test-cmd", "true",
                         "--name", "arm")
        self.assertEqual(code, 0)
        run_dir = self.root / "runs" / "myapp" / "arm"
        run = self.run_block(run_dir)
        head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(run["base_sha"], head)
        self.assertRegex(run["base_sha"], re.compile(r"^[0-9a-f]{40}$"), "a full commit id")
        self.assertIsInstance(run["handback_tree_sha256"], str)
        self.assertEqual(run["handback_tree_sha256"], tree_digest(run_dir / "tree"))


if __name__ == "__main__":
    unittest.main()
