"""A write is a mutation, not a message.

The record used to believe the action log: `write_file` reporting success counted as a write
even when the bytes were identical, and a file changed through the shell counted as nothing at
all. The first moved `first_src_step` off a no-op; the second produced a record that said
`no-write` beside a `first_src_step` the same run had set from the tree. Both are claims about
the artifact, so both are now read from the artifact.
"""

import tempfile
import unittest
from pathlib import Path

from ninny.actions import Action
from ninny.config import Task
from ninny.env import Environment
from ninny.sandbox import Sandbox
from ninny.tdd import TDDPolicy


def build_task(root: Path) -> Task:
    return Task(
        root=root,
        name="tiny",
        spec="",
        tree_src=root,
        oracle_dir=None,
        test_cmd="true",
        oracle_cmd=None,
        test_globs=["tests/own/**"],
        src_globs=["src/**"],
        protected_globs=[],
        preflight=[],
        step_limit=10,
        timeout_s=10,
        test_timeout_s=10,
    )


class MutationBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        (self.work / "src").mkdir()
        (self.work / "src" / "thing.py").write_text("value = 0\n")
        (self.work / "tests" / "own").mkdir(parents=True)
        self.task = build_task(self.work)
        self.env = Environment(self.work, Sandbox(), timeout=10, test_cmd="true", test_timeout=10)

    def tearDown(self):
        self._tmp.cleanup()

    def policy(self, mode: str = "request") -> TDDPolicy:
        return TDDPolicy(mode, self.task, self.work)

    def run_action(self, policy, state, action, step):
        observation = self.env.execute(action)
        policy.observe(action, observation, state, step)
        policy.observe_tree(state, step)
        return observation


class ANoopWriteIsNotAWrite(MutationBase):
    def test_identical_bytes_do_not_count(self):
        policy = self.policy()
        state = policy.new_state()
        action = Action(name="write_file", args={"path": "src/thing.py", "content": "value = 0\n"})

        observation = self.run_action(policy, state, action, 1)

        self.assertTrue(observation.ok)
        self.assertFalse(observation.mutated)
        self.assertEqual(state.write_steps, [])
        self.assertEqual(state.noop_writes, [[1, "src/thing.py"]])
        self.assertIsNone(state.first_src_step)
        self.assertEqual(state.verdict(), "no-write")

    def test_a_real_change_still_counts(self):
        policy = self.policy()
        state = policy.new_state()
        action = Action(name="write_file", args={"path": "src/thing.py", "content": "value = 1\n"})

        self.run_action(policy, state, action, 1)

        self.assertEqual(state.write_steps, [[1, "src/thing.py"]])
        self.assertEqual(state.noop_writes, [])
        self.assertEqual(state.first_src_step, 1)

    def test_a_self_edit_is_not_a_write(self):
        policy = self.policy()
        state = policy.new_state()
        action = Action(name="edit_file", args={
            "path": "src/thing.py", "old_string": "value", "new_string": "value",
        })

        observation = self.run_action(policy, state, action, 1)

        self.assertTrue(observation.ok)
        self.assertFalse(observation.mutated)
        self.assertEqual(state.write_steps, [])
        self.assertEqual(state.noop_writes, [[1, "src/thing.py"]])


class AShellWriteIsAMutation(MutationBase):
    def test_a_shell_write_counts_and_names_its_step(self):
        policy = self.policy()
        state = policy.new_state()
        action = Action(name="bash", args={"command": "printf 'other = 2\\n' > src/other.py"})

        observation = self.run_action(policy, state, action, 2)

        self.assertTrue(observation.ok)
        self.assertEqual(state.write_steps, [[2, "src/other.py"]])
        self.assertEqual(state.first_src_step, 2)
        # The old record answered `no-write` here while `first_src_step` was 2.
        self.assertEqual(state.verdict(), "no-tests")
        self.assertFalse(state.wrote_nothing)

    def test_a_shell_test_write_is_a_test_file(self):
        policy = self.policy()
        state = policy.new_state()
        action = Action(name="bash", args={
            "command": "printf 'def test_x():\\n    assert False\\n' > tests/own/test_x.py",
        })

        self.run_action(policy, state, action, 3)

        self.assertEqual(state.first_test_step, 3)
        self.assertIn("tests/own/test_x.py", state.test_files)
        self.assertIsNone(state.first_src_step)

    def test_a_deleted_source_file_is_a_write(self):
        policy = self.policy()
        state = policy.new_state()
        action = Action(name="bash", args={"command": "rm src/thing.py"})

        self.run_action(policy, state, action, 4)

        self.assertEqual(state.write_steps, [[4, "src/thing.py"]])
        self.assertEqual(state.first_src_step, 4)
        self.assertIsNone(state.red_step)

    def test_a_deleted_test_file_is_not_a_test_write(self):
        (self.work / "tests" / "own" / "test_x.py").write_text("def test_x():\n    pass\n")
        policy = self.policy()
        state = policy.new_state()
        action = Action(name="bash", args={"command": "rm tests/own/test_x.py"})

        self.run_action(policy, state, action, 6)

        self.assertEqual(state.write_steps, [[6, "tests/own/test_x.py"]])
        self.assertEqual(state.test_files, [])
        self.assertIsNone(state.first_test_step)

    def test_an_unchanged_tree_is_still_no_write(self):
        policy = self.policy()
        state = policy.new_state()

        self.run_action(policy, state, Action(name="bash", args={"command": "true"}), 5)

        self.assertEqual(state.write_steps, [])
        self.assertTrue(state.wrote_nothing)
        self.assertEqual(state.verdict(), "no-write")


if __name__ == "__main__":
    unittest.main()
