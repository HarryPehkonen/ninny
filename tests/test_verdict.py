"""The verdict an orchestrator reads instead of prose.

`result.json` carries 25 fields under `tdd` plus an `exit_status`, and a caller that wants to know
"may I apply this patch?" had to know which five to AND together. The exit code is the API:

    0  artifact present       submitted, red before the first source write, the suite handed back
                              is the suite that went red, green observed after the last write
    1  handed back, unproven  submitted, but at least one of those is false; `reasons` names them
    2  did not hand back      nothing to grade (StepLimit, wall clock, repeated format errors)

Three rules these tests pin. A **missing field is exit 2** with `record incomplete: <field>` --
never a silent pass, because a verifier that passes on absent evidence is the failure the whole
repo is built to catch. **Reasons are plural and specific**: an orchestrator routes on them, so
"unproven" alone is not an answer. And the line is **deterministic**: the same record produces the
same bytes, because a verifier whose output moves cannot be diffed or replayed.
"""

import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from ninny.verdict import (EXIT_ARTIFACT, EXIT_NO_HANDBACK, EXIT_UNPROVEN, verdict_of,
                           with_verification)

A_REAL_ARM = Path(__file__).resolve().parent.parent / "runs/dogfood-stamp/ab-editfile2-1/result.json"


def a_record(**over) -> dict:
    """A record that earns exit 0, then whatever the test breaks."""
    tdd = {
        "mode": "enforce",
        "verdict": "red-first",
        "red_step": 14,
        "first_src_step": 15,
        "last_src_step": 20,
        "red_before_code": True,
        "suite_frozen_since_red": True,
        "green_after_last_write": True,
        "bypass_detected": [],
        "harness_runs": [],
    }
    tdd.update(over.pop("tdd", {}))
    record = {"exit_status": "Submitted", "steps": 28, "cost_usd": 0.01, "tdd": tdd}
    record.update(over)
    return record


class TheThreeExits(unittest.TestCase):
    def test_a_complete_run_is_the_artifact(self):
        code, line = verdict_of(a_record())
        self.assertEqual(code, EXIT_ARTIFACT)
        self.assertEqual(line["verdict"], "artifact")
        self.assertEqual(line["reasons"], [])

    def test_a_submission_missing_one_property_is_unproven(self):
        code, line = verdict_of(a_record(tdd={"suite_frozen_since_red": False}))
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertEqual(line["verdict"], "unproven")
        self.assertEqual(len(line["reasons"]), 1)
        self.assertIn("suite", line["reasons"][0])

    def test_nothing_handed_back_is_not_a_verdict_on_anything(self):
        code, line = verdict_of(a_record(exit_status="StepLimit"))
        self.assertEqual(code, EXIT_NO_HANDBACK)
        self.assertEqual(line["verdict"], "no-handback")
        self.assertIn("StepLimit", line["reasons"][0])


class EveryWayARunIsUnproven(unittest.TestCase):
    def test_a_red_that_came_after_the_code(self):
        code, line = verdict_of(a_record(tdd={"red_before_code": False, "verdict": "red-after-code"}))
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertTrue(any("red before" in r for r in line["reasons"]), line["reasons"])

    def test_no_green_after_the_last_write(self):
        code, line = verdict_of(a_record(tdd={"green_after_last_write": False}))
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertTrue(any("green" in r for r in line["reasons"]), line["reasons"])

    def test_a_suite_that_is_not_the_suite_that_went_red(self):
        code, line = verdict_of(a_record(tdd={"suite_frozen_since_red": False}))
        self.assertTrue(any("went red" in r for r in line["reasons"]), line["reasons"])

    def test_a_write_that_went_round_the_tools(self):
        code, line = verdict_of(a_record(tdd={"bypass_detected": [[15, "src/thing.py"]]}))
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertTrue(any("round the tools" in r for r in line["reasons"]), line["reasons"])

    def test_every_reason_is_listed_not_just_the_first(self):
        code, line = verdict_of(a_record(tdd={"red_before_code": False,
                                              "suite_frozen_since_red": False,
                                              "green_after_last_write": False}))
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertEqual(len(line["reasons"]), 3, line["reasons"])


class AMissingFieldIsNeverAPass(unittest.TestCase):
    def test_an_absent_tdd_field_is_exit_two_and_names_itself(self):
        record = a_record()
        del record["tdd"]["suite_frozen_since_red"]
        code, line = verdict_of(record)
        self.assertEqual(code, EXIT_NO_HANDBACK)
        self.assertIn("record incomplete: tdd.suite_frozen_since_red", line["reasons"])

    def test_a_record_with_no_tdd_block_at_all_is_exit_two(self):
        code, line = verdict_of({"exit_status": "Submitted", "steps": 3})
        self.assertEqual(code, EXIT_NO_HANDBACK)
        self.assertTrue(all("record incomplete" in r for r in line["reasons"]), line["reasons"])


class TheLineIsDeterministic(unittest.TestCase):
    def test_the_same_record_produces_the_same_bytes(self):
        first = json.dumps(verdict_of(a_record())[1], sort_keys=True)
        second = json.dumps(verdict_of(a_record())[1], sort_keys=True)
        self.assertEqual(first, second)

    def test_the_line_carries_the_evidence_and_not_just_the_label(self):
        _, line = verdict_of(a_record())
        for key in ("exit_status", "order", "red_step", "first_src_step", "green_after_last_write",
                    "suite_frozen_since_red", "bypass_detected", "steps", "cost_usd"):
            self.assertIn(key, line, f"an orchestrator routing on this needs {key}")


PATCH = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-value = 0\n+value = 1\n"
PATCH_SHA = hashlib.sha256(PATCH.encode()).hexdigest()


def a_verification(**over) -> dict:
    """What `ninny verify` writes for a handback that reproduced and passed, then the test's edits."""
    record = {"verified": True, "exit": 0, "reasons": [], "patch_sha256": PATCH_SHA,
              "command": "bash oracle/gate.sh", "command_exit": 0}
    record.update(over)
    return record


class AnArtifactNeedsACurrentVerification(unittest.TestCase):
    """`verdict_of` reads the record; `with_verification` holds its `artifact` to `ninny verify`."""

    def test_a_verified_artifact_stays_the_artifact(self):
        code, line = with_verification(*verdict_of(a_record()), a_verification(), PATCH_SHA)
        self.assertEqual(code, EXIT_ARTIFACT)
        self.assertEqual(line["verdict"], "artifact")
        self.assertEqual(line["exit"], EXIT_ARTIFACT)
        self.assertEqual(line["reasons"], [])
        self.assertIs(line["verified"], True)

    def test_an_artifact_never_verified_is_unproven(self):
        code, line = with_verification(*verdict_of(a_record()), None, PATCH_SHA)
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertEqual(line["verdict"], "unproven")
        self.assertEqual(line["exit"], EXIT_UNPROVEN)
        self.assertEqual(line["reasons"],
                         ["not independently verified: run `ninny verify <run>` first"])
        self.assertIs(line["verified"], False)

    def test_a_failed_verification_is_unproven_and_carries_its_reasons(self):
        failed = a_verification(verified=False, exit=1,
                                reasons=["patch does not apply", "acceptance command exited 1"])
        code, line = with_verification(*verdict_of(a_record()), failed, PATCH_SHA)
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertEqual(line["verdict"], "unproven")
        self.assertEqual(line["reasons"], ["independent verification failed: "
                                           "patch does not apply; acceptance command exited 1"])
        self.assertIs(line["verified"], False)

    def test_a_failed_verification_with_no_reasons_still_says_so(self):
        code, line = with_verification(*verdict_of(a_record()),
                                       a_verification(verified=False, reasons=[]), PATCH_SHA)
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertEqual(line["reasons"], ["independent verification failed: no reason recorded"])

    def test_a_truthy_verified_that_is_not_true_is_not_a_pass(self):
        code, _ = with_verification(*verdict_of(a_record()), a_verification(verified="yes"),
                                    PATCH_SHA)
        self.assertEqual(code, EXIT_UNPROVEN)

    def test_a_verification_of_a_different_patch_is_stale(self):
        code, line = with_verification(*verdict_of(a_record()), a_verification(),
                                       hashlib.sha256(b"another patch").hexdigest())
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertEqual(line["verdict"], "unproven")
        self.assertEqual(line["reasons"],
                         ["verification is stale: diff.patch changed since it was verified"])
        self.assertIs(line["verified"], False)

    def test_a_verification_written_before_it_named_its_patch_is_stale(self):
        old = a_verification()
        del old["patch_sha256"]
        code, line = with_verification(*verdict_of(a_record()), old, PATCH_SHA)
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertIn("predates patch hashing", line["reasons"][0])

    def test_an_unproven_record_stays_unproven_whatever_the_verification_says(self):
        before = verdict_of(a_record(tdd={"green_after_last_write": False}))
        code, line = with_verification(*before, a_verification(), PATCH_SHA)
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertEqual(line["reasons"], before[1]["reasons"])
        self.assertIs(line["verified"], False)

    def test_no_handback_stays_no_handback_whatever_the_verification_says(self):
        before = verdict_of(a_record(exit_status="StepLimit"))
        for verification in (None, a_verification()):
            code, line = with_verification(*before, verification, PATCH_SHA)
            self.assertEqual(code, EXIT_NO_HANDBACK)
            self.assertEqual(line["verdict"], "no-handback")
            self.assertEqual(line["reasons"], before[1]["reasons"])
            self.assertIs(line["verified"], False)

    def test_the_same_inputs_give_the_same_bytes_and_the_input_line_is_untouched(self):
        code, line = verdict_of(a_record())
        untouched = json.dumps(line, sort_keys=True)
        first = json.dumps(with_verification(code, line, None, PATCH_SHA)[1], sort_keys=True)
        second = json.dumps(with_verification(code, line, None, PATCH_SHA)[1], sort_keys=True)
        self.assertEqual(first, second)
        self.assertEqual(json.dumps(line, sort_keys=True), untouched)


class ARecordFromThisCampaign(unittest.TestCase):
    """The line has to agree with a record a real arm actually wrote."""

    @unittest.skipUnless(A_REAL_ARM.exists(), "runs/ is gitignored: nothing to check here")
    def test_the_editfile_arm_earns_the_artifact(self):
        code, line = verdict_of(json.loads(A_REAL_ARM.read_text()))
        self.assertEqual(code, EXIT_ARTIFACT, line)
        self.assertEqual(line["order"], "red-first")
        self.assertEqual(line["bypass_detected"], [])


def verdict_on(run_dir: Path, run: str | None = None) -> tuple[int, list[str]]:
    """`ninny verdict` on a run directory: (exit code, the lines it printed)."""
    from ninny.cli import cmd_verdict

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cmd_verdict(SimpleNamespace(run=run or str(run_dir)))
    return code, out.getvalue().strip().splitlines()


def a_run_dir(root: Path, *, verification: dict | None = None, patch: str = PATCH) -> Path:
    """A run directory with a record that earns `artifact`, its patch, and (optionally) verify.json."""
    (root / "result.json").write_text(json.dumps(a_record()))
    (root / "diff.patch").write_text(patch)
    if verification is not None:
        (root / "verify.json").write_text(json.dumps(verification))
    return root


class TheCommandLine(unittest.TestCase):
    def test_cmd_verdict_prints_one_json_line_and_returns_its_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = a_run_dir(Path(tmp), verification=a_verification())
            code, printed = verdict_on(run_dir, run=str(run_dir / "result.json"))
        self.assertEqual(code, EXIT_ARTIFACT)
        self.assertEqual(len(printed), 1, printed)
        line = json.loads(printed[0])
        self.assertEqual(line["verdict"], "artifact")
        self.assertIs(line["verified"], True)
        self.assertEqual(line["verification"], str(run_dir / "verify.json"))

    def test_an_artifact_with_no_verify_json_is_exit_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = a_run_dir(Path(tmp))
            code, printed = verdict_on(run_dir)
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertEqual(len(printed), 1, printed)
        line = json.loads(printed[0])
        self.assertEqual(line["verdict"], "unproven")
        self.assertIs(line["verified"], False)
        self.assertIsNone(line["verification"])
        self.assertIn("not independently verified", line["reasons"][0])

    def test_a_verify_json_for_a_different_patch_is_stale_and_exit_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = a_run_dir(Path(tmp), verification=a_verification(),
                                patch=PATCH.replace("value = 1", "value = 2"))
            code, printed = verdict_on(run_dir)
        self.assertEqual(code, EXIT_UNPROVEN)
        line = json.loads(printed[0])
        self.assertIs(line["verified"], False)
        self.assertIn("stale", line["reasons"][0])

    def test_a_malformed_verify_json_is_a_failed_verification_not_a_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = a_run_dir(Path(tmp))
            (run_dir / "verify.json").write_text("{not json")
            code, printed = verdict_on(run_dir)
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertEqual(len(printed), 1, printed)
        line = json.loads(printed[0])
        self.assertIs(line["verified"], False)
        self.assertIn("independent verification failed: unreadable verify.json", line["reasons"][0])

    def test_a_verify_json_that_is_not_an_object_is_a_failed_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = a_run_dir(Path(tmp))
            (run_dir / "verify.json").write_text("[true]")
            code, printed = verdict_on(run_dir)
        self.assertEqual(code, EXIT_UNPROVEN)
        self.assertIn("not a JSON object", json.loads(printed[0])["reasons"][0])

    def test_a_missing_run_directory_is_exit_two_with_a_sentence(self):
        code, printed = verdict_on(Path("/nonexistent/run/dir"))
        self.assertEqual(code, EXIT_NO_HANDBACK)
        self.assertIs(json.loads(printed[0])["verified"], False)


if __name__ == "__main__":
    unittest.main()
