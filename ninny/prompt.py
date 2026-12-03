"""The prompts: one system message, one instance message.

The structure follows mini-swe-agent: a terse system message, then an instance
message carrying the task, the rules, the submit sentinel and the system
information block.
"""

from __future__ import annotations

import platform

from ninny import SUBMIT_SENTINEL, __version__
from ninny.tdd import NOT_A_RED, phases_block

SYSTEM_TEMPLATE = "You are a helpful assistant that can interact with a computer."

INSTANCE_TEMPLATE = """Please complete this task:

<task>
{spec}
</task>

You are working in {workdir}. Everything you need is there.

## How to act

Each reply must contain at least one tool call.

1. `bash` -- run a shell command. Every action runs in a fresh shell, so `cd` and
   exported variables do NOT persist between actions; combine them in one command
   instead (`cd build && make`). {sandbox_note}
2. `write_file` -- write a file, creating parent directories. Prefer this over a
   heredoc: quoting a whole file through a shell is where models most often
   corrupt their own work.
3. `edit_file` -- change part of an existing file in place: give the exact text to replace
   and what to replace it with. Use this instead of rewriting a file you are changing
   one function of; it replaces only when that text appears exactly once.
4. `read_file` -- read a file, optionally with a line range.
5. `run_tests` -- run your own tests and see the result. A non-zero exit means they
   failed.

Finish by calling `bash` with exactly this command and nothing else:
`echo {sentinel}`
After that you cannot continue working on the task.

{tdd_block}
## Working rules

- File changes persist between actions; shell state does not.
- Work in small steps: change something, then run something that shows whether it
  worked.
- Do not ask questions. Nobody is watching until you submit.

<system_information>
{ninny} on {system} {release} {machine}
</system_information>
"""

TESTING_BLOCK = """## Testing

The harness records whether a failing test was observed before your first source write. This
run does **not** enforce test-first: writes are not refused, and you may change the source
first -- the record will say that is what happened. To make it show test-first, write a test
under {test_globs}, run it with `run_tests`, and see it fail before you change the source.

The run names the phase it thinks you are in:

{phases}

{seal}

{not_a_red}

"""

#: What the record does with the suite. There is one behaviour now, so there is one notice:
#: the hash comparison at handback is telemetry, not a seal. It says what will be recorded,
#: never that a write will be refused.
SEAL_NOTICE = """## The suite is compared at handback

The record compares the test files you hand back against the test files that were red.
Change a file that was red -- with `write_file`, with `edit_file`, from the shell, or by moving
it out of the way -- and the run is recorded as a changed suite: "a failing test was seen
first" then describes a suite you no longer have. Test files you ADD afterwards are counted
separately.

Two different things can be wrong:

- **The implementation is wrong.** Then the suite is doing its job: keep going until it is
  green.
- **A test you wrote is wrong.** Fix it, and the record will show the suite changed after the
  red. Saying so in your final message is better than leaving a red suite behind.

And whatever you do: **never hand back a suite you have not run since your last change.**
A suite nobody ran after the last edit is a claim, not an observation."""


def render_instance(task, workdir: str, sandbox_note: str) -> str:
    # replace() rather than format(): the block is prose, and one stray brace in a later
    # edit should not be able to raise at run time.
    block = (
        TESTING_BLOCK.replace("{test_globs}", ", ".join(task.test_globs))
        .replace("{phases}", phases_block())
        .replace("{not_a_red}", NOT_A_RED)
        .replace("{seal}", SEAL_NOTICE)
    )
    return INSTANCE_TEMPLATE.format(
        spec=task.spec.strip(),
        workdir=workdir,
        sandbox_note=sandbox_note,
        sentinel=SUBMIT_SENTINEL,
        tdd_block=block,
        ninny=f"ninny {__version__}",
        system=platform.system(),
        release=platform.release(),
        machine=platform.machine(),
    )


def format_error_message(response, note: str, wire: str) -> str:
    """What the model is told when its reply contained no usable action."""
    if response.finish_reason == "length":
        return (
            "Your previous reply was cut off at the output token limit before it contained a "
            "tool call. Be more concise and finish with exactly one tool call."
        )
    if wire == "completions":
        return (
            "Your previous reply contained no action. Reply with a fenced block, for example:\n"
            "```bash\nls -la\n```\n"
            "or\n```write_file src/thing.cpp\n<the whole file>\n```\n"
            "For the test loop use:\n```run_tests\n```"
        )
    return (
        "Your previous reply contained no tool call, so nothing happened. "
        "Every reply must contain at least one tool call: bash, write_file, edit_file, "
        "read_file or run_tests."
        + (f"\n({note})" if note else "")
    )
