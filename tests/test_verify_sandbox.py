"""`ninny verify` runs the acceptance command inside bubblewrap when it can, and says so in the record.

The same hand-built, task-shaped handback as `test_verify_run`, verified four ways: inside bwrap (only
where a bwrap binary is installed), explicitly on the host, with a bwrap that is not there, and with
`auto`. The rebuild and hash comparison are the same in every case; what changes is where the command
ran and what `verify.json` says about it.
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from ninny.verify import EXIT_CANNOT, EXIT_VERIFIED, verify_run
from tests.test_verify_run import a_run, a_task, quietly


class VerifyInsideTheSandbox(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.run_dir = a_run(self.root, a_task(self.root))

    def verify(self, **kwargs):
        result, out, err = quietly(verify_run, self.run_dir, out=self.root / "scratch", **kwargs)
        record = json.loads((self.run_dir / "verify.json").read_text())
        return result, record, err

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not installed")
    def test_a_good_handback_verifies_inside_bwrap(self):
        result, record, err = self.verify(sandbox="bwrap")
        self.assertEqual(result.exit_code, EXIT_VERIFIED, result.reasons)
        self.assertEqual(result.sandbox, "bwrap")
        self.assertEqual(record["sandbox"], "bwrap")
        self.assertNotIn("NO SANDBOX", err, "a sandboxed run must not claim to be unsandboxed")
        self.assertTrue(any(line.startswith("sandbox: bubblewrap") for line in result.stages),
                        result.stages)

    def test_the_same_handback_on_the_host_says_so(self):
        result, record, err = self.verify(sandbox="none")
        self.assertEqual(result.exit_code, EXIT_VERIFIED, result.reasons)
        self.assertEqual(record["sandbox"], "none")
        self.assertIn("NO SANDBOX", err)

    def test_a_requested_bwrap_that_is_not_there_runs_nothing(self):
        result, record, err = self.verify(sandbox="bwrap", bwrap_path="/nonexistent/bwrap")
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn("bubblewrap", "; ".join(result.reasons))
        self.assertIsNone(result.command_exit, "the acceptance command ran anyway")
        self.assertEqual(result.stages, [], "verification went past the sandbox check")
        self.assertNotIn("NO SANDBOX", err, "a refused bwrap fell back to the host")
        self.assertEqual(record["exit"], EXIT_CANNOT)

    def test_an_unknown_sandbox_is_refused(self):
        result, _, _ = self.verify(sandbox="docker")
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn("unknown sandbox 'docker'", result.reasons)

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap is not installed")
    def test_an_extra_bind_is_recorded_and_visible(self):
        extra = self.root / "toolchain"
        extra.mkdir()
        (extra / "marker").write_text("here")
        result, record, _ = self.verify(sandbox="bwrap", bind=[str(extra)])
        self.assertEqual(result.exit_code, EXIT_VERIFIED, result.reasons)
        self.assertEqual(record["binds"], [str(extra)])
        self.assertTrue(any(str(extra) in line for line in result.stages), result.stages)

    def test_a_missing_bind_is_cannot_verify(self):
        result, _, _ = self.verify(sandbox="none", bind=["/nonexistent/toolchain"])
        self.assertEqual(result.exit_code, EXIT_CANNOT)
        self.assertIn("bind path does not exist", "; ".join(result.reasons))

    def test_auto_resolves_to_one_of_the_two(self):
        result, record, _ = self.verify(sandbox="auto")
        self.assertIn(record["sandbox"], {"none", "bwrap"})
        self.assertEqual(record["sandbox"], result.sandbox)
        self.assertEqual(result.exit_code, EXIT_VERIFIED, result.reasons)


if __name__ == "__main__":
    unittest.main()
