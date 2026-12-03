"""Test-first, as a state machine rather than a sentence.

Every harness we measured *asks* for tests first, in prose, and gets it 0 times
out of 27 runs. Ninny records whether it happened, and can refuse the two file
tools when you ask it to enforce the order.

Modes beyond `off`:

    request   never refuse anything; record what happened. The default, and the
              control condition -- it asks what the other harnesses ask, and keeps
              the record they do not.
    enforce   refuse a write into the source tree through write_file/edit_file
              until a test file exists AND a run_tests action has returned
              non-zero. The intervention.
    split     two rounds: the same refusal, and after the red the suite is sealed
              read-only, so what ships is what failed.
    reverse   allow the code first and require tests before the run may submit.
              The control that makes the claim about ORDER rather than about how
              many tests happened to get written.

Enforcement covers the two file tools. A write through the shell is classified
from the command text when it can be, and otherwise shows up as a bypass in the
record -- visible, not prevented. In `request` there is nothing to bypass.
"""

from __future__ import annotations

import subprocess
import time
import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from ninny.actions import WRITE_ACTIONS
from ninny.artifacts import is_ignored
from ninny.env import FAILED_EXIT, NOTHING_RAN_EXIT, PASSED_EXIT

MODES = ("off", "request", "enforce", "reverse", "split")


# The phases the run moves through, named so the MODEL is told where it is. The state has
# carried `phase` since the beginning and never said so out loud; these are the words for it,
# and they are the same words in the prompt, in a refusal, and in the observation after an
# action -- one definition, three readers.
PHASE_ORDER = ("test", "impl", "done")
PHASE_LABELS = {"test": "RED-FIRST", "impl": "GREEN", "done": "HAND BACK"}
PHASE_JOBS = {
    "test": "write a test that RUNS and fails",
    "impl": "implement until the suite passes",
    "done": "submit; the record must show the red before the source",
}
# A test that never ran is not a red. A build error, an import error or an empty collection
# is exit 2, and a model that has just read `cc1plus: fatal error` reads that as a failure it
# earned. This sentence is the one that has to reach it, at the moment it happens.
NOT_A_RED = (
    "A test that never ran is not a red: a build error, an import error or a suite\n"
    "that collects nothing is exit 2 -- nothing ran -- and the harness does not bank\n"
    "it. Make it compile and assert something that is wrong, then run it again."
)

# Round two, said at the moment it becomes true. Every sentence here used to be a paragraph in
# the preamble, read before the model knew what any of it referred to: the seal is live now, the
# files it names are the ones that just failed, and the rule about handing back a suite nobody
# ran applies to the tree in front of it. The text moved to where it is true; nothing was added.
ROUND_TWO = {
    "split": (
        "\n\nThe suite is sealed from here. Writing under the test globs is refused, and the "
        "files that were red are read-only in the shell too, so what you hand back has to be "
        "the tests that failed. If a sealed test is wrong and the code cannot satisfy it, say "
        "so in your final message -- that is the one case where handing back red is right, and "
        "never because the implementation is inconvenient. You may still ADD test files; the "
        "record counts them separately. And never hand back a suite you have not run since "
        "your last change."
    ),
}


def phase_line(phase: str) -> str:
    """`1/3 RED-FIRST -- write a test that RUNS and fails`."""
    phase = phase if phase in PHASE_LABELS else PHASE_ORDER[0]
    return (
        f"{PHASE_ORDER.index(phase) + 1}/{len(PHASE_ORDER)} {PHASE_LABELS[phase]}"
        f" -- {PHASE_JOBS[phase]}"
    )


def phases_line() -> str:
    """The sequence, for the plan line a human reads before the run starts."""
    return " -> ".join(PHASE_LABELS[p] for p in PHASE_ORDER)


def phases_block() -> str:
    """The sequence, for the prompt."""
    return "\n".join(
        f"{index}. {PHASE_LABELS[p]} -- {PHASE_JOBS[p]}"
        for index, p in enumerate(PHASE_ORDER, 1)
    )


@dataclass
class TDDState:
    mode: str
    phase: str = "test"
    # The once-only line the model is told when the phase moves, so a phase change
    # is never silent. Deliberately not serialised: it is a message, not a measurement
    # (the trajectory stores the message itself).
    phase_news: str = ""
    test_files: list[str] = field(default_factory=list)
    #: Every file MUTATION observed, as [step, path], test files included. The tree is the
    #: arbiter, so a change made through the shell appears here too, and a write that changed
    #: nothing does not. Empty means no file under the task's globs changed; see `wrote_nothing`.
    write_steps: list[list] = field(default_factory=list)
    #: File-tool writes that reported success and changed no bytes, as [step, path]. Kept apart
    #: so a reader can tell "the model wrote code" from "the model rewrote a file with its own
    #: contents" -- the second is not a source write and used to move `first_src_step` anyway.
    noop_writes: list[list] = field(default_factory=list)
    #: What the model was TOLD, as [step, kind]: `silence` (nothing written at the halfway point)
    #: and `budget` (the steps nearly gone). Without it, an arm that was told and an arm that was
    #: not read identically in the record, and the experiment could not be scored.
    told: list[list] = field(default_factory=list)
    first_test_step: int | None = None
    first_src_step: int | None = None
    red_step: int | None = None
    red_exit: int | None = None
    test_runs: list[list[int]] = field(default_factory=list)
    # The counts the runner reported, as [step, count], for the runs that reported one.
    # Kept beside test_runs rather than inside it so the documented shape of test_runs
    # (step, exit code) does not change under anyone reading the record.
    test_counts: list[list[int]] = field(default_factory=list)
    # The observation gap. `red-first` describes the ORDER of the writes; this describes
    # whether the suite was observed at all after the code it is supposed to describe.
    # Three live `bits` arms handed back a correct implementation and a suite nobody had run
    # for twenty-plus steps, and the record could not see it: one RED at step 8 made
    # `own_gate_red` true for the rest of the run.
    last_run_step: int | None = None
    last_src_step: int | None = None
    #: Runs the HARNESS made, not the model: [step, exit]. A submit arrived without an
    #: observation of the tree being handed back, so the harness took one and said so here.
    harness_runs: list[list[int]] = field(default_factory=list)
    suite_stale_at_submit: bool = False
    #: What the HARNESS observed after the run was already over -- runs it made itself, because a
    #: run that dies at the step limit leaves a patch nobody can judge: [step, kind, exit, seconds].
    #: `kind` is "check" (the task's declared cheap check) or "suite" (its acceptance command).
    limit_runs: list[list] = field(default_factory=list)

    # The declared cheap check, run after every write that landed: [[step, exit_code, seconds]].
    # The same numbers the delegate was shown, so the record and the model never disagree.
    checks: list[list] = field(default_factory=list)
    refusals: list[list] = field(default_factory=list)
    bypass_detected: list[list] = field(default_factory=list)
    submit_refusals: int = 0
    red_submit_refusals: int = 0
    # The test suite as it was at the RED observation, {relpath: sha256}, and the step the
    # seal was taken. The order of the writes is one claim; the provenance of the artifact
    # is another. A run can bank a real red and then rewrite the suite that red came from,
    # and `red-first` stays true while the tests that ship are not the tests that failed.
    sealed: dict[str, str] | None = None
    seal_step: int | None = None
    suite_frozen_since_red: bool | None = None
    suite_changed_after_red: list[str] = field(default_factory=list)
    #: Test files that appeared after the red. Not a broken seal -- the red suite is still
    #: in there, unchanged -- but a reader should not have to diff to find them.
    tests_added_after_red: list[str] = field(default_factory=list)
    #: Whether the sealed files were made read-only (the sandbox enforces it) or only
    #: refused by the gate (nothing stops the shell). "Reported" and "enforced" differ.
    sealed_readonly: bool = False
    #: Which rule applied to the red: a test file the model wrote (benchmark), or any observed
    #: failure of the tree's own suite (a repository). Copied from the task when the state is
    #: created so the record can be read without the task, and so `verdict` agrees with it.
    require_test_file: bool = True
    #: Whether the run was TOLD which paths are tests. A repository run declares none unless the
    #: caller passes `--test-glob`, and without it no write can be classified at all -- so the verdict
    #: says `unmeasured` rather than claiming the run wrote no test file. Copied from the task, like
    #: the field above, so the record still reads without it.
    globs_declared: bool = True

    @property
    def own_gate_red(self) -> bool:
        """The arm's own test command was last seen failing."""
        return bool(self.test_runs) and self.test_runs[-1][1] != 0

    @property
    def suite_stale(self) -> bool:
        """No test run has been observed since the last source change.

        A run at the same step as the write counts as fresh: the order within one step is
        not recorded, and reading it as stale would invent a fact the record does not have.
        """
        if self.last_run_step is None:
            return True
        return self.last_src_step is not None and self.last_src_step > self.last_run_step

    @property
    def green_after_last_write(self) -> bool | None:
        """Whether the shipped tree was last observed green; None when nothing covers it.

        None is not a failure and not a pass: it means the suite was never run against the
        code that is being handed back, and a reader should be told that rather than shown
        a green light nobody earned.
        """
        if self.last_run_step is None or self.suite_stale:
            return None
        return bool(self.test_runs) and self.test_runs[-1][1] == PASSED_EXIT

    @property
    def red_ok(self) -> bool:
        """A failing test has been observed, and something exists to fail.

        In a benchmark that something is a test file the model wrote; in a repository it is the
        suite that was already there, and `require_test_file` says which. Either way exit 2 is
        not a red -- a run that collected nothing did not fail, it did not happen.
        """
        if self.red_step is None:
            return False
        if not self.require_test_file:
            return True
        return self.first_test_step is not None and self.red_step >= self.first_test_step

    @property
    def red_before_code(self) -> bool:
        """A RED was seen, and it happened before the first source write."""
        return self.red_ok and (self.first_src_step is None or self.red_step < self.first_src_step)

    @property
    def wrote_nothing(self) -> bool:
        """No file under the task's globs changed, by any route.

        `no-tests` in a benchmark means "you wrote no test file" -- it presumes the run entered
        the test-first loop and skipped a step. A run that changed nothing never entered it, so
        `refusals=0` and `bypasses=0` are true of it and say nothing about compliance. This is
        the flag that tells the two apart, and the word the summary leads with.

        Read from the tree, not the action log: a run whose every edit went through a shell
        heredoc used to report `no-write` here while its record showed `first_src_step` set by
        the same reconciliation. The two labels contradicted each other in one record.

        Hit for real 2026-10-27: `protekt-shotgun-1` spent 40 steps and 706 seconds reading a
        123-TU C++ repository, wrote nothing, and was summarised as `refusals=0, bypasses=0`
        beside a verdict of `no-tests`.
        """
        return not self.write_steps

    def verdict(self) -> str:
        if self.wrote_nothing:
            return "no-write"
        if not self.test_files:
            # `no-tests` claims the run wrote no test FILE, and that claim needs a definition of "test
            # file". Without --test-glob there is none, so no write can be classified: measured on a
            # run whose step-12 write WAS its test file and whose verdict still read `no-tests`
            # (harrisbook post 35). The label was the defect, not the behaviour.
            return "unmeasured" if not self.globs_declared else "no-tests"
        if not self.red_ok:
            return "no-red"
        if self.first_src_step is None:
            return "red-no-impl"
        return "red-first" if self.red_step < self.first_src_step else "red-after-code"

    def record_limit_run(self, step: int, kind: str, exit_code: int, seconds: float) -> None:
        """One observation made after the model had already stopped.

        The handback rule runs the suite when a handback is stale; this is that rule at the other
        exit. Recorded like `harness_runs`, so a reader can always tell whose step it was and never
        mistakes a run the harness made for one the model chose.
        """
        self.limit_runs.append([step, kind, exit_code, round(seconds, 1)])


    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "phase": self.phase,
            "verdict": self.verdict(),
            "write_steps": list(self.write_steps),
            "noop_writes": list(self.noop_writes),
            "told": list(self.told),
            #: Which rule decided the red. A record can then be read without its task, and a
            #: repository run is not graded against a benchmark's claim about its suite.
            "require_test_file": self.require_test_file,
            #: Whether the run was told which paths are tests. False means no label of "test" or
            #: "source" in this record was earned, and `unmeasured` is the verdict that says so.
            "globs_declared": self.globs_declared,
            "test_files": self.test_files,
            "first_test_step": self.first_test_step,
            "first_src_step": self.first_src_step,
            "red_step": self.red_step,
            "red_exit": self.red_exit,
            "red_before_code": self.red_before_code,
            "test_runs": self.test_runs,
            # The case counts the runner reported, [step, count] per run that reported one.
            # A suite that shrank asserts less without failing, and this is the only trace.
            "test_counts": self.test_counts,
            "last_run_step": self.last_run_step,
            "last_src_step": self.last_src_step,
            "suite_stale_at_submit": self.suite_stale_at_submit,
            # Who ran the suite at handback, and what the tree it was run against looked
            # like: None = never observed, True = seen green, False = seen failing.
            "green_after_last_write": self.green_after_last_write,
            "harness_runs": self.harness_runs,
            "checks": self.checks,
            "limit_runs": self.limit_runs,
            "refusals": self.refusals,
            "bypass_detected": self.bypass_detected,
            "submit_refusals": self.submit_refusals,
            "red_submit_refusals": self.red_submit_refusals,
            "own_gate_red": self.own_gate_red,
            "seal_step": self.seal_step,
            "suite_frozen_since_red": self.suite_frozen_since_red,
            "suite_changed_after_red": self.suite_changed_after_red,
            "tests_added_after_red": self.tests_added_after_red,
            "sealed_readonly": self.sealed_readonly,
        }


def snapshot(workdir: Path, globs: list[str]) -> dict[str, str]:
    """Content hash of the files matching `globs`, for change detection.

    mtime is not enough. Two writes inside the same filesystem timestamp tick are
    indistinguishable, and a fast bypass would go unnoticed -- which this
    detector discovered for itself when its own test did exactly that.
    """
    out: dict[str, str] = {}
    for pattern in globs:
        # A bare "**" means the whole tree. A repository declares exactly that (`src_globs` is ["**"]
        # in `repo_task`), and stripping a suffix it does not have left the root as a directory
        # literally named "**" -- which never exists, so the walk found no files and the tree
        # reconciliation could not see the writes it exists to see.
        base = "." if pattern == "**" else (pattern[:-3] if pattern.endswith("/**") else pattern)
        root = workdir / base
        paths = [root] if root.is_file() else (sorted(root.rglob("*")) if root.is_dir() else [])
        for path in paths:
            rel = path.relative_to(workdir)
            # Bytecode caches are not source. Running the tests creates them, so
            # counting them made the suite's own run look like a source edit.
            if path.is_file() and not is_ignored(rel):
                try:
                    out[str(rel)] = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError:
                    continue
    return out


#: How long the declared cheap check may take after a write. Small on purpose: the point is that it
#: costs seconds, not the minutes an acceptance command costs. Measured on a 126-translation-unit
#: repository: 4 s incremental against 120 s for the full gate. A check that needs longer is
#: mis-declared, and the record says so -- 124, cut off.
CHEAP_CHECK_TIMEOUT = 60


def run_one(cmd: str, workdir: Path, timeout_s: int) -> tuple[int, float]:
    """One declared command, timed. Its exit code is kept as it is.

    0 ran and passed, 1 ran and failed, 124 was cut off, 126 never started, 127 not found. Every
    caller here reports these numbers rather than judging them, which is the whole reason Ninny can
    run a suite it has never seen in a language it does not know.
    """
    started = time.monotonic()
    try:
        completed = subprocess.run(cmd, shell=True, cwd=str(workdir), capture_output=True,
                                   text=True, timeout=timeout_s)
        code = completed.returncode
    except subprocess.TimeoutExpired:
        code = 124
    except OSError:
        code = 126
    return code, round(time.monotonic() - started, 1)


def cheap_check_line(code: int, seconds: float) -> str:
    """One terse line for the delegate: the exit code and the time, nothing else, ever.

    No compiler output, no guessed diagnosis, and therefore no language. The meaning of the number
    is in the prompt's exit-code table, the same table for every language there is.
    """
    return f"the harness ran the declared check: exit {code} ({seconds}s)"


def run_at_limit(check_cmd: str | None, suite_cmd: str, workdir: Path,
                  timeout_s: int) -> list[list]:
    """Run the declared commands in the tree the arm left behind, and time them.

    Called after a run has already ended: it spends no tokens and changes nothing about the run. It
    exists because of a measured failure -- an arm on a 126-translation-unit repository spent 40 of 40
    steps, wrote 15 files, never ran the acceptance command once, and left a tree that did not compile.
    Its record could say it had produced a patch and nothing else: not whether the tree built, not
    whether the suite ran, not what either answered.

    `check_cmd` is the declared cheap check (a task's `[runner] build`, or a repository run's
    `--check-cmd`). It is None when nothing is declared, which for a toolchain with no build step is
    the honest answer rather than a faked one. Both exit codes are kept as they are -- 0 ran and
    passed, 1 ran and failed, 2/126/127 never ran -- so "did not compile" is never read as a red.
    """
    runs: list[list] = []
    for kind, cmd in (("check", check_cmd), ("suite", suite_cmd)):
        if not cmd:
            continue
        code, seconds = run_one(cmd, workdir, timeout_s)
        runs.append([0, kind, code, seconds])
    return runs


def budget_note(step_limit: int, state: TDDState, step: int) -> tuple[str, str] | None:
    """The note the model should be TOLD now, or None. Told, not blocked.

    Two live repository runs spent every step they had reading -- 40 of 40 and 30 of 30, not one
    write, not one test, not one edit between them -- and in both cases the loop gave no sign that
    the budget existed and no sign that a brief's reconnaissance was over. The phase news intervenes
    when a rule is broken; this intervenes when a budget is being spent, which no rule governs.

    Each note is said ONCE, like the no-red submit nudge: a note that repeats stops being information
    and becomes something to re-read every step. Returns (kind, text); the caller records the kind in
    `state.told`, so a run that was told can be told apart from one that was not.
    """
    kinds = {kind for _, kind in state.told}
    if "silence" not in kinds and state.wrote_nothing and step > step_limit * 0.5:
        return "silence", (
            f"You have spent {step} of {step_limit} steps and written nothing yet. Reading is not the "
            "deliverable -- the handback is a patch. Take the first file the task names, write the "
            "first failing test, and iterate from there."
        )
    # Its mirror, and the same reasoning. A run that has written something and never observed
    # anything is exploring without feedback -- post 37 measured exactly that: nine writes, no
    # acceptance command run in forty steps, and a note to go and run it arriving at step 35 of 40,
    # where it could no longer be obeyed. "Get the ground truth" is early work; "hand back what you
    # have" is the only instruction that belongs at the end.
    if (not state.wrote_nothing and not state.test_runs
            and "verify" not in kinds and step > step_limit * 0.5):
        return "verify", (
            f"Half of your {step_limit} steps are gone and nothing has been observed yet: you have "
            "written, and neither a test nor the acceptance command has run. The run is judged on the "
            "artifact, and an artifact nobody has observed is a guess. Run the acceptance command now, "
            "while there are still steps left to act on what it says."
        )

    if step_limit - step < max(3, int(step_limit * 0.15)):
        green = any(code == 0 for _, code in state.test_runs)
        # The two notes stand on the same step, so they are alternatives rather than a sequence: the
        # SPECIFIC one wins where it applies, and after either the other never follows it. (post 33)
        if not green and "verify" not in kinds and "budget" not in kinds:
            return "verify", (
                f"{step_limit - step} of {step_limit} steps remain and nothing has gone green yet. "
                "The handback is judged on the artifact: a patch that does not build, or whose suite "
                "was never run, cannot be applied and cannot be believed. Run the acceptance command "
                "now, and fix what it says before writing anything else."
            )
        if "budget" not in kinds and "verify" not in kinds:
            return "budget", (
                f"{step_limit - step} of {step_limit} steps remain. Hand back what you have now: a patch "
                "that is incomplete but runs is judged on its merits, while a run that ends at the step "
                "limit is judged on nothing at all."
            )
    return None


class TDDPolicy:
    def __init__(self, mode: str, task, workdir: str | Path, require_green: bool = True):
        if mode not in MODES:
            raise ValueError(f"unknown tdd mode {mode!r}; expected one of {', '.join(MODES)}")
        self.mode = mode
        self.task = task
        self.workdir = Path(workdir).resolve()
        self.require_green = require_green
        # Both halves of what a run may mutate. A test file written through the shell is as real
        # as one written with the tool, and the old src-only walk could not see it.
        self._baseline_src = snapshot(self.workdir, self._watched_globs())

    def _watched_globs(self) -> list[str]:
        """Every glob the reconciliation watches, de-duplicated, in a stable order."""
        globs = list(self.task.src_globs)
        # A bare "**" already covers a test directory; walking it twice buys nothing.
        if "**" in globs:
            return ["**"]
        for glob in self.task.test_globs:
            if glob not in globs:
                globs.append(glob)
        return globs

    def new_state(self) -> TDDState:
        # Copied from the task rather than read off it later: the state is the record, and a
        # record that cannot be read without its task is not much of one. getattr keeps the
        # doubles in the existing tests working.
        globs = getattr(self.task, "test_globs", None)
        return TDDState(
            mode=self.mode,
            phase="impl" if self.mode in ("off", "reverse") else "test",
            require_test_file=getattr(self.task, "require_test_file", True),
            # An ABSENT attribute means the double does not declare anything. An empty list is a
            # declaration that nothing was declared -- a repository run without --test-glob -- and
            # that is the fact the verdict needs.
            globs_declared=True if globs is None else bool(globs),
        )

    def _rel(self, path: str) -> str:
        """Where a spelled path lands, relative to the working tree.

        Follows `..`, `.` and absolute prefixes the way a real write does, so the
        gate classifies the destination and not the spelling. Returns the empty
        string when the path lands outside the working tree — nothing the file
        tools may write is ever spelled that way.
        """
        candidate = Path(path)
        target = candidate if candidate.is_absolute() else (self.workdir / candidate)
        try:
            resolved = target.resolve()
        except OSError:
            resolved = target
        try:
            return resolved.relative_to(self.workdir).as_posix()
        except ValueError:
            return ""

    def _lands_outside(self, path: str) -> bool:
        return self._rel(path) == ""

    # ---------------------------------------------------------------------- gate
    def gate(self, action, state: TDDState, step: int, src_write_suspect: str = "") -> str:
        """Return a refusal message to send back to the model, or '' to allow."""
        path = action.path if action.name in WRITE_ACTIONS else src_write_suspect
        rel = self._rel(path) if path else ""
        if rel and self.task.is_protected(rel):
            state.refusals.append([step, f"protected: {rel}"])
            return self._protected_message(rel)

        # Handing back a tree its own tests say is broken is not a finished run, and
        # that holds in every mode: this is not test-first, it is "is it green?".
        # Refused once and then let through, like the no-RED submit rule, so a run
        # cannot be trapped in a loop it cannot win.
        if action.is_submit() and self.require_green and state.own_gate_red:
            state.red_submit_refusals += 1
            if state.red_submit_refusals <= 1:
                state.refusals.append([step, "submit on a red tree"])
                return self._red_tree_message()

        if self.mode not in ("enforce", "split"):
            return ""

        # A path that never lands inside the working tree cannot be a legitimate
        # write, in the test phase or after it.
        if path and self._lands_outside(path):
            state.refusals.append([step, f"outside: {path}"])
            return self._refusal_message(path, phase=state.phase)

        # `split`: two rounds are the protocol. Once a red is banked the suite is sealed, so
        # the tests that ship have to be the tests that went red -- a guarantee `enforce`
        # cannot give, because it orders the writes and says nothing about the artifact.
        #
        # Sealed PER FILE, not per directory. What went red is what gets frozen; a NEW test
        # file is still allowed, because the suite the red came from is still in there,
        # unchanged, and adding to it is usually good work.
        #
        # NO DOOR, and that is deliberate. There used to be one -- a suite that could not RUN
        # (exit 2) could be edited again, on the reasoning that nobody can be held to a suite
        # that does not run. A live arm walked through it: it broke its own source until the
        # suite would not import (exit 2 at step 26), was refused at step 24, and was ALLOWED at
        # step 28 -- and the write landed, because the file tool writes from this process, and
        # the read-only bind only reaches inside the bash sandbox. Two layers, two paths, and
        # the door was the gap between them. A sealed file provably RAN (the seal is taken at a
        # run that returned 1), so a later exit 2 comes from a new unsealed file or from the
        # model's own source edits -- both of which it can still fix. There is nothing left that
        # needs the door, and a sealed file now has no write path at all.
        if self.mode == "split" and state.phase != "test" and state.sealed:
            if action.name in WRITE_ACTIONS and rel in state.sealed:
                state.refusals.append([step, f"sealed: {rel}"])
                return self._sealed_message(rel, state.seal_step)

        if state.phase != "test":
            return ""
        if action.name in WRITE_ACTIONS:
            if self.task.is_src_path(rel) and not self.task.is_test_path(rel) and not state.red_ok:
                state.refusals.append([step, rel])
                return self._refusal_message(rel, phase=state.phase)
        if action.name == "bash" and src_write_suspect and not state.red_ok:
            if rel and self.task.is_src_path(rel) and not self.task.is_test_path(rel):
                state.refusals.append([step, f"bash -> {src_write_suspect}"])
                return self._refusal_message(src_write_suspect, via_shell=True, phase=state.phase)
        if action.is_submit() and not state.red_ok:
            state.submit_refusals += 1
            if state.submit_refusals <= 1:
                state.refusals.append([step, "submit"])
                return self._refusal_message("the whole task", on_submit=True, phase=state.phase)
        return ""

    def gate_submit_reverse(self, state: TDDState, step: int) -> str:
        """In reverse mode, tests are required before submitting -- the control."""
        if self.mode != "reverse":
            return ""
        if state.first_test_step is None or (
            state.first_src_step is not None and state.first_test_step <= state.first_src_step
        ):
            state.submit_refusals += 1
            if state.submit_refusals <= 2:
                state.refusals.append([step, "submit (reverse: no tests after the code)"])
                return (
                    "Refused: the implementation exists but no tests were written after it. "
                    "Write tests for it using write_file under "
                    f"{', '.join(self.task.test_globs)}, run them with run_tests, then submit."
                )
        return ""

    def _red_tree_message(self) -> str:
        return (
            "Refused: your own tests are failing -- the last run_tests run exited non-zero -- "
            "so this is not finished. Fix the code or the test, run it again with run_tests, "
            "and submit when it is green. A handover on a red tree is not a result."
        )

    def _protected_message(self, rel: str) -> str:
        return (
            f"Refused: {rel} is part of the instrument that measures this run, not the work. "
            "Edit it and the record stops meaning anything. Implement the task in "
            f"{', '.join(self.task.src_globs)} and write your tests under "
            f"{', '.join(self.task.test_globs)}."
        )

    def _enter(self, state: TDDState, phase: str, step: int) -> None:
        """Move the phase, and say so once.

        The news is one-shot because it is guidance rather than state: the model is told the
        red is banked and the next phase has begun, and after that the prompt is the reminder.
        """
        if state.phase == phase:
            return
        state.phase = phase
        if phase == "impl":
            state.phase_news = (
                f"Red banked at step {step} -- the suite ran and failed, which is the "
                f"observation this gate wanted. Now {phase_line('impl')}."
                + ROUND_TWO.get(self.mode, "")
            )
        else:
            state.phase_news = f"Phase: {phase_line(phase)}."

    def note_for(self, action, observation, state: TDDState) -> str:
        """The one line the model is told after an action ran, or "".

        Two moments earn an interruption, and they are the two ways a run goes wrong in
        silence: the phase moved (a red was banked, so implementation is allowed now), or the
        suite reported that NOTHING RAN. A model that has just read `cc1plus: fatal error`
        reads exit 2 as a failure it earned; saying otherwise at that moment is the whole
        reason for naming the phases at all.
        """
        if state.phase_news:
            news, state.phase_news = state.phase_news, ""
            return news
        if action.name != "run_tests" or state.red_ok:
            return ""
        if observation.exit_code == NOTHING_RAN_EXIT:
            return "Nothing ran (exit 2), so nothing was observed and no red was banked. " + NOT_A_RED
        return ""

    def _refusal_message(
        self, rel: str, via_shell: bool = False, on_submit: bool = False, phase: str = "test"
    ) -> str:
        how = "A shell command tried to write" if via_shell else "That write"
        # The first step has to fit the run. A benchmark declares its test globs, so naming
        # them says exactly which files count. A repository without `--test-glob` declares
        # none, and `', '.join([])` renders as an empty gap -- "write a test under  with
        # write_file" -- an instruction with the destination missing, which is how a model
        # ends up guessing. With no globs, say the true thing instead: the suite already
        # there is what has to fail first.
        if self.task.test_globs:
            first_step = (
                f"1. write a test under {', '.join(self.task.test_globs)} with write_file\n"
            )
        else:
            first_step = (
                "1. the repository's own suite has to fail first: write a test file (or make "
                "an existing one fail) with write_file, or run the suite as it stands with "
                "run_tests if it is already red\n"
            )
        return (
            f"Refused (test-first is enforced in this run). {how} to {rel} before any test "
            "has been seen to fail.\n"
            f"You are in {phase_line(phase)}.\n"
            + first_step
            +
            "2. run it with run_tests and look at the failure it reports\n"
            "3. then write the implementation\n"
            + NOT_A_RED
            + "\n"
            "This is not a hint about style: the run records whether a failing test was seen "
            "first, and it cannot be recorded if it did not happen."
        )

    def _sealed_message(self, rel: str, sealed_at) -> str:
        return (
            f"Refused ({rel} was sealed at step {sealed_at}). A red was banked, and from that "
            "point the files that failed are frozen: the tests that ship have to be the tests "
            "that were red, and this run is recorded as to whether they are.\n"
            "This file has no write path left -- the shell cannot rewrite, delete or move it, "
            "and neither can this tool, whatever state the suite is in.\n"
            "Write the implementation and run the suite as often as you like. You may still ADD "
            "new test files; the record notes them separately. If a sealed test is wrong and the "
            "implementation cannot satisfy it, say so in your final message instead of editing "
            "it. Handing back a red suite is allowed, and a truthful one is worth more than a "
            "green one."
        )

    # ------------------------------------------------------------------- observe
    def observe(self, action, observation, state: TDDState, step: int) -> None:
        if action.name in WRITE_ACTIONS:
            rel = self._rel(action.path)
            # `None` is what a unit-test double reports: not measured, so keep the old reading.
            mutated = getattr(observation, "mutated", None) is not False
            if observation.ok and not mutated:
                state.noop_writes.append([step, rel])
            if observation.ok and mutated:
                state.write_steps.append([step, rel])
            if self.task.is_test_path(rel) and observation.ok and mutated:
                if rel not in state.test_files:
                    state.test_files.append(rel)
                if state.first_test_step is None:
                    state.first_test_step = step
            elif self.task.is_src_path(rel) and observation.ok and mutated:
                # With no test globs nothing can be classified: `is_test_path` is False for every
                # path, so this branch would label the first write -- test file or not -- as the
                # first SOURCE write. Measured on a repository run whose step-12 write was
                # tests/test_char_length.py and whose record said first_src_step: 12 (post 35).
                if state.first_src_step is None and state.globs_declared:
                    state.first_src_step = step
                state.last_src_step = step
                if state.red_ok:
                    self._enter(state, "impl", step)
        elif action.name == "run_tests":
            code = observation.exit_code if observation.exit_code is not None else -1
            state.test_runs.append([step, code])
            state.last_run_step = step
            # The count, when the task's runner reported one. It is what makes a suite
            # getting smaller visible: nothing fails, it just asserts less.
            count = getattr(observation, "tests", None)
            if count is not None:
                state.test_counts.append([step, count])
            # A failing run is only a RED observation if there was a test file to
            # fail. The own-test runner fails on purpose when the suite is empty, so
            # without this a run could bank an early red_step just by running the
            # test command before writing anything -- and be reported as red-first.
            #
            # And it is only an observation if the suite RAN. Exit 2 is the contract's
            # "could not run" -- a build error, an import error, a suite with nothing to
            # collect -- where nothing was executed and therefore nothing was observed.
            # The code used to be indistinguishable from a failure, which is how a C++
            # build error became the banked RED of a run reported `red-first` off it.
            # The run still lands in `test_runs` with its code, so the evidence stays.
            ran_and_failed = code not in (PASSED_EXIT, NOTHING_RAN_EXIT) and code != -1
            had_a_test_to_fail = ran_and_failed and state.first_test_step is not None
            if had_a_test_to_fail and state.red_step is None:
                state.red_step = step
                state.red_exit = code
                # Seal the suite where it went red. Read back from the tree at handback,
                # not from the action log, so that a rewrite the log cannot see -- a shell
                # heredoc, sed, a script -- counts exactly like one through write_file.
                state.sealed = snapshot(self.workdir, self.task.test_globs)
                state.seal_step = step
            if state.red_ok:
                self._enter(state, "impl", step)
        elif action.is_submit():
            self._enter(state, "done", step)

    def note_harness_run(self, state: TDDState, step: int, exit_code: int) -> None:
        """Record a run the HARNESS made, because the model's submit came without one.

        It lands in `test_runs` too, because every later question -- is it green, is it
        stale -- is about the most recent observation, whoever took it. It lands in
        `harness_runs` as well, so a reader can always tell whose step it was, and
        `suite_stale_at_submit` keeps the fact that the model handed back a tree it had
        not run, whether or not the harness then found it green.
        """
        state.test_runs.append([step, exit_code])
        state.harness_runs.append([step, exit_code])
        state.last_run_step = step
        state.suite_stale_at_submit = True
        if state.red_ok:
            self._enter(state, "impl", step)

    def close_seal(self, state: TDDState) -> None:
        """Was the suite handed back the suite that was red?

        The verdict is read from the tree, never from the action log, so a test file
        rewritten through a route the log cannot see -- a shell heredoc, sed, a script --
        counts the same as one rewritten with write_file.

        `suite_frozen_since_red` stays None when no red was ever banked: there is nothing
        to seal, and reporting `yes` there would claim a guarantee the run never earned.
        """
        if state.sealed is None:
            return
        current = snapshot(self.workdir, self.task.test_globs)
        # Two different facts, kept apart on purpose. A file that was red and changed is the
        # seal broken -- the tests that shipped are not the tests that failed. A file ADDED
        # after the red is usually good work: the suite the red came from is still in there,
        # unchanged, and still passing. Collapsing them into one `changed` list threw away
        # that distinction, and made `frozen=no` mean two things at once.
        state.suite_changed_after_red = sorted(
            path for path in state.sealed if state.sealed.get(path) != current.get(path)
        )
        state.tests_added_after_red = sorted(path for path in current if path not in state.sealed)
        state.suite_frozen_since_red = not state.suite_changed_after_red

    def observe_tree(self, state: TDDState, step: int) -> None:
        """Reconcile the record against the tree, which is the ground truth.

        A source change made through a route the action log cannot see -- a shell
        heredoc, sed, a script -- still counts as a source change, so the first one
        sets `first_src_step`. Without this the verdict can silently read
        `red-no-impl` for a run that wrote its code first.

        A bypass is only a bypass where the gate was supposed to refuse. In the other
        modes nothing was gated, so recording one would mislabel the control arm of a
        comparison as a run that cheated.
        """
        current = snapshot(self.workdir, self._watched_globs())
        changed = [path for path, signature in current.items()
                   if self._baseline_src.get(path) != signature]
        # A deletion is a mutation too, and this walk could not see one before: the file is
        # simply absent from `current`.
        removed = [path for path in self._baseline_src if path not in current]
        mutations = changed + removed

        # The tree, not the action log, decides what was written. Every change is recorded once,
        # whether it came from write_file, edit_file, a heredoc or a script; `observe` records a
        # tool write at the step it happened and this de-duplicates that entry.
        for path in mutations:
            entry = [step, path]
            if entry not in state.write_steps:
                state.write_steps.append(entry)
            if self.task.is_test_path(path):
                # A DELETED test file was not a test written. Only a file that exists and
                # changed can be the test the red came from; a removal is recorded as a
                # mutation above and nowhere near `first_test_step`.
                if path in changed and state.globs_declared:
                    if path not in state.test_files:
                        state.test_files.append(path)
                    if state.first_test_step is None or step < state.first_test_step:
                        state.first_test_step = step
            elif self.task.is_src_path(path) and state.globs_declared:
                if state.first_src_step is None or step < state.first_src_step:
                    state.first_src_step = step

        # Gated for the same reason as `observe`: a changed file is not a SOURCE file when
        # nothing declared what a source is. `last_src_step` stays ungated -- it is a timing
        # fact about the last write, and it is true whatever that write turned out to be.
        if any(self.task.is_src_path(path) and not self.task.is_test_path(path)
               for path in mutations):
            state.last_src_step = step

        if self.mode == "enforce" and state.phase == "test":
            for path in mutations:
                # A bypass is a SOURCE write made while the gate was refusing source writes. With
                # `src_globs = ["**"]` every changed file appears here, so `is_test_path` is the only
                # thing separating a test write -- which is what the mode asks for -- from a bypass.
                # Without it a delegate that wrote its own test file was recorded as having cheated
                # (measured: NameGenerator, arm ng-utf8-2, step 11, whose write was its test file).
                if self.task.is_test_path(path):
                    continue
                entry = [step, path]
                if entry not in state.bypass_detected:
                    state.bypass_detected.append(entry)
        self._baseline_src = current
