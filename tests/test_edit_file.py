"""The fifth action, and every place where a write is special.

`write_file` takes the complete file, which is the wrong tool for changing one function inside a
four-hundred-line one: on `tasks/dogfood-stamp` all three arms reached for a bash heredoc instead,
and the bypass detector caught every one of those writes afterwards. The answer to that is a tool,
not a wall -- `edit_file` replaces an exact single occurrence, and refuses zero or several, because
a wrong guess about *which* occurrence to change corrupts a file silently.

Half of these tests are here for the other reason a new write tool is dangerous: the gate, the seal
and the write bookkeeping all keyed on the literal name `write_file`. A write tool that is not on
that list is a new way around all three.
"""

import tempfile
import unittest
from pathlib import Path

from ninny.actions import ACTION_NAMES, TOOLS, WRITE_ACTIONS, Action, validate
from ninny.env import Environment
from ninny.sandbox import build_sandbox
from tests.test_tdd import TDDBase

TEST_FILE = "tests/own/test_thing.py"


def an_edit(path: str, old: str = "beta", new: str = "BETA") -> Action:
    return Action(name="edit_file", args={"path": path, "old_string": old, "new_string": new})


class EditFileAction(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.work = Path(self._tmp.name)
        (self.work / "src").mkdir()
        self.target = self.work / "src" / "thing.py"
        self.target.write_text("alpha\nbeta\ngamma\n")
        self.env = Environment(self.work, build_sandbox("none"), timeout=5,
                               test_cmd="true", test_timeout=5)

    def edit(self, old="beta", new="BETA"):
        return self.env.execute(an_edit("src/thing.py", old, new))

    # ---------------------------------------------------------------- the tool
    def test_it_is_offered_and_named(self):
        names = [tool["function"]["name"] for tool in TOOLS]
        self.assertIn("edit_file", names)
        self.assertIn("edit_file", ACTION_NAMES)

    def test_it_is_declared_a_write(self):
        self.assertIn("edit_file", WRITE_ACTIONS)
        self.assertIn("write_file", WRITE_ACTIONS)

    def test_a_missing_argument_is_explained(self):
        self.assertIn("old_string", validate(an_edit("src/thing.py", old="", new="x")))
        self.assertIn("new_string", validate(Action(name="edit_file",
                                                    args={"path": "src/thing.py", "old_string": "a"})))
        bad = Action(name="edit_file", args={"old_string": "a", "new_string": "b"})
        self.assertIn("path", validate(bad))

    # ---------------------------------------------------------------- exact once
    def test_it_replaces_the_one_occurrence(self):
        observation = self.edit()
        self.assertTrue(observation.ok, observation.output)
        self.assertEqual(self.target.read_text(), "alpha\nBETA\ngamma\n")

    def test_zero_matches_is_refused_and_the_file_is_untouched(self):
        before = self.target.read_text()
        observation = self.edit(old="not in this file")
        self.assertFalse(observation.ok)
        self.assertEqual(observation.note, "refused")
        self.assertIn("does not appear", observation.output)
        self.assertEqual(self.target.read_text(), before)

    def test_two_matches_is_refused_and_the_file_is_untouched(self):
        self.target.write_text("beta\nmiddle\nbeta\n")
        before = self.target.read_text()
        observation = self.edit()
        self.assertFalse(observation.ok)
        self.assertIn("appears 2 times", observation.output)
        self.assertEqual(self.target.read_text(), before)

    def test_a_file_that_is_not_there_is_a_refusal_that_points_at_write_file(self):
        observation = self.env.execute(an_edit("src/absent.py"))
        self.assertFalse(observation.ok)
        self.assertIn("write_file", observation.output)

    def test_an_empty_old_string_is_a_refusal(self):
        observation = self.edit(old="")
        self.assertFalse(observation.ok)
        self.assertIn("old_string", observation.output)

    def test_a_single_replacement_only(self):
        self.target.write_text("beta\nbeta\n")
        observation = self.env.execute(an_edit("src/thing.py", "beta\nbeta", "BETA"))
        self.assertTrue(observation.ok, observation.output)
        self.assertEqual(self.target.read_text(), "BETA\n")


class AnEditIsRecordedAsAWrite(TDDBase):
    """A new way to write must not be a new way past the RECORD."""

    def test_a_source_edit_before_a_red_is_allowed_and_recorded(self):
        policy = self.policy_for()
        state = policy.new_state()
        self.assertTrue(self.allow(policy, state, an_edit("src/thing.py")))
        self.apply(policy, state, an_edit("src/thing.py"), step=4)
        self.assertEqual(state.first_src_step, 4)
        self.assertEqual(state.last_src_step, 4)

    def test_changing_the_red_suite_is_reported_not_refused(self):
        policy = self.policy_for()
        state = policy.new_state()
        (self.work / TEST_FILE).parent.mkdir(parents=True, exist_ok=True)
        (self.work / TEST_FILE).write_text("assert False\n")
        self.apply(policy, state, self.write(TEST_FILE, "assert False\n"), step=3)
        self.apply(policy, state, self.run_tests(), exit_code=1, step=4)
        self.assertTrue(state.sealed, "the red should have taken a seal")
        self.assertTrue(self.allow(policy, state, an_edit(TEST_FILE)),
                        "without a gate, the edit is allowed")
        (self.work / TEST_FILE).write_text("assert True\n")
        policy.close_seal(state)
        self.assertFalse(state.suite_frozen_since_red)
        self.assertEqual(state.suite_changed_after_red, [TEST_FILE])

    def test_a_protected_path_cannot_be_edited(self):
        policy = self.policy_for()
        state = policy.new_state()
        self.assertFalse(self.allow(policy, state, an_edit("tools/run.sh")),
                         "tools/ is not the agent's to edit")


if __name__ == "__main__":
    unittest.main()
