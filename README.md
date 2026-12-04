# Ninny

A tiny coding-agent harness that **records how the work was done** -- whether a failing test
came before the code, and the evidence for both.

Ninny answers two questions about a model writing code, and keeps the evidence for both:

1. **What did it do?** Every run leaves a record, a diff, and an oracle log — plus a
   transcript in your state directory and a one-line index over every invocation.
2. **Was there a failing test before the implementation?** That is a first-class result,
   named in the record, not a claim in a prompt.

It exists because asking for test-first in prose does not make it happen -- every harness asks,
and none of them could tell you whether it did. Ninny records the answer, with the evidence.

Ninny is small on purpose: five actions, one loop, no dependencies, and a record you can
check by hand.

Most delegates hand back a diff and a sentence -- *implemented, tests pass*. Ninny hands back a
record, and a verdict a caller can gate on. A run whose tests went red before the source changed,
once `ninny verify` has rebuilt its handback and passed the acceptance command on it, prints this
(fields trimmed):

```console
$ python3 -m ninny verify runs/roman/dogfood-verify-1 >/dev/null 2>&1
$ python3 -m ninny verdict runs/roman/dogfood-verify-1
{"bypass_detected": [], "exit": 0, "exit_status": "Submitted", "first_src_step": 5,
 "green_after_last_write": true, "order": "red-first", "reasons": [], "red_step": 4, "steps": 12,
 "suite_frozen_since_red": true, "verdict": "artifact",
 "verification": "runs/roman/dogfood-verify-1/verify.json", "verified": true}
```

A run whose first failing test came after the source changed prints exit 1, and `reasons` names
the order it saw. **0** artifact present: the record is complete **and** a current `verify.json`
(written by `ninny verify`) says the handback reproduces from its starting tree and the acceptance
command passed -- **1** handed back, unproven, including never verified or verified against a
different `diff.patch` -- **2** nothing was handed back at all. Prose is not part of that
contract. The idea in one line: *a delegate whose handback is evidence.*

## What Ninny does with a run

Ninny does not enforce test-first. Every run has one shape: it records whether a failing test
was observed before the first source write, and it keeps the evidence for that claim.

Two things are refused, and neither is a test order:

- a write into the instrument that measures the run (`protected_globs`);
- a submit on a tree whose last observed suite run was red -- **once**, because a handback
  nobody can apply is not a result.

A write is never refused for being early. `--test-glob` does not turn anything on; it tells the
record which paths are tests and which are source. Without it nothing can be classified, and the
verdict says `unmeasured` rather than `no-tests`.

The record is the deliverable: `red-first` / `red-after-code` / `no-red` / `no-tests` /
`unmeasured`, the step each observation happened, every file mutation including shell writes and
deletions, and whether the suite handed back is the suite that went red.

---

## Built on mini-swe-agent

Ninny is a **fork of [mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent) 2.4.6**
by Kilian A. Lieret and Carlos E. Jimenez, released under the MIT licence. The upstream
project describes itself as *"The 100 line AI agent that solves GitHub issues or helps you
in your command line"* — and that minimalism is the root of this one. Its loop shape, its
single `bash`-plus-submit interface, its submit sentinel, its format-error repair and its
trajectory format are all upstream's design, and they are the reason a harness like this
could be written at all.

What Ninny changes is one thesis: mini asks *did the work get done*; Ninny asks *did the
work get done, and is there any evidence about how*. That required a re-implementation on
the standard library (see [Zero dependencies](#zero-dependencies)) and the additions
described below. Where this project is wrong, the fault is Ninny's, not upstream's.

- [NOTICE](NOTICE) — exactly what came from upstream, version and URL included.
- [LICENSE.md](LICENSE.md) — the upstream MIT notice preserved verbatim, plus Ninny's.
- Ninny is **not** mini-swe-agent and must never be described as such. The MIT licence
  grants no trademark rights, and mislabelling a fork is how credit gets lost.

## What it is not

No MCP. No multi-agent. No plugin system. No daemon, no server, no browser. Five actions,
one loop, and a record. The additions are allowed only when a *measured* failure justifies
one — there is a note in the source for every one of them.

It is also not a worker. Ninny is an **instrument**: it measures what a model-and-task
does. The shape it can handle is one module, well specified, decided by the repo's own gate
or an oracle, on a disposable tree. Five actions, one of them a surgical edit; whether that is
enough for a multi-file refactor is an open measurement, and
pretending otherwise is how a harness grows a plugin registry.

## Install

Ninny has no dependencies, so there is nothing to resolve and no virtualenv to prepare.

```bash
# nothing to install at all
git clone https://github.com/HarryPehkonen/ninny && cd ninny
python3 -m ninny doctor

# as a command, ephemeral, no install and no state left behind
uvx --from . ninny doctor
uvx --from git+https://github.com/HarryPehkonen/ninny ninny doctor   # same code path

# as a command, persistent
uv tool install git+https://github.com/HarryPehkonen/ninny          # or pipx, or pip
uv tool uninstall ninny                                            # undoes it
```

Once Ninny is published to PyPI those shorten to `uv tool install ninny` / `pip install ninny`.

**For an agent, the ephemeral route is the one to reach for.** An agent cannot be handed a
venv-activation step or a dependency resolution in the middle of a task; `uvx --from … ninny
run …` is one line, no install, no state, nothing to clean up, and it runs on whatever Python
uv picks — it chose **3.14** for me on a project whose classifiers then stopped at 3.13. That
is what zero dependencies buys.

Verified in this order: `python3 -m ninny doctor` with nothing installed; `uvx --from .
ninny doctor` ephemeral from a clone; and, once this repository was public,
`uvx --from git+https://github.com/HarryPehkonen/ninny ninny doctor`, which builds the
package out of GitHub and runs it with no third-party import.

### Zero dependencies

Ninny imports only the standard library, and that is not a slogan — the whole suite passes
with site-packages switched off:

```
python3 -S -m unittest discover -s tests -t .    # expect OK; the count grows, so trust OK, not a number
```

Run on **Python 3.11, 3.12, 3.13 and 3.14**, green on each, with no code changes
between them. `requires-python = ">=3.11"` because `tomllib` is the one modern thing it uses.

This is a deliberate reversal of the upstream design, for a measured reason: mini-swe-agent
declares **14 runtime requirements** (35 `Requires-Dist` lines in total; the other 21 sit
behind the `dev`/`modal`/`contree` extras, which are not what an install pulls), and
**litellm — one of the 14 — pulls in `mcp`**. That is the transitive source of a plugin
protocol inside what should be a 400-line loop; it is why installing mini needs
`--with "mcp>=2.2.0,<3"` to avoid a `ModuleNotFoundError` on the call path. `import
litellm` also costs 2.7 s before any work happens. Dropping it dropped all of that.

## Quickstart

```bash
# 0. prove the task grades the way it must, before spending anything on it
python3 -m ninny verify-task --task tasks/roman

# the same, from a project whose fixtures live in ./.ninny -- no flag at all
cd myproject && python3 -m ninny verify-task

# 1. see what this machine can do
python3 -m ninny doctor

# 2. run a model against a task
python3 -m ninny run --task tasks/roman --model <model-id> --provider local

# 3. judge it YOURSELF. The harness never grades its own subject.
python3 -m ninny check --task tasks/roman --tree runs/roman/<arm>/tree

# 4. rebuild the handback from the starting tree and run the acceptance command on the rebuild:
#    0 verified, 1 failed, 2 cannot verify. It runs the patch's code inside bubblewrap when
#    a bwrap is found; --sandbox none runs it ON THE HOST, as you, and says NO SANDBOX.
python3 -m ninny verify runs/roman/<arm>

# 5. and ask whether the handback is evidence at all: 0 artifact, 1 unproven, 2 nothing back.
#    0 requires step 4's verify.json, for this diff.patch; without it the answer is 1.
python3 -m ninny verdict runs/roman/<arm>
```

Step 2 prints a record; step 3 is the artifact's verdict and step 5 the handback's. `verify` comes
after the run and before the `verdict`, because the verdict reads what it wrote. `--provider` may be
omitted: it defaults to `local`, whose endpoint
`python3 -m ninny doctor` prints. The summary line has this shape; every number in it comes from
the record, and the record is read after the process exits:

```
test-first: <verdict>  (red_step=<step> (exit <code>), first_src_step=<step>,
                        writes=<n>, noop_writes=<n>, refusals=<n>, bypasses=<n>,
                        suite_frozen=<note>)
  diff:       <added>, <changed>, <deleted> (+<lines> -<lines>)
  log:        <the durable transcript>
```

The artifact is a separate, hand-run judgement of the tree the run left behind:

```
$ python3 -m ninny check --task tasks/roman --tree runs/roman/<arm>/tree
ACCEPTANCE: <n> tests, 0 failed
GATE PASSED
exit 0
```

## What every run leaves behind

A number you cannot re-derive is a rumour. A run directory holds five things; `check` adds
a sixth, and `verify` two more:

- `trajectory.json` / `trajectory.md` — the record: every step, every refusal, the verdict, the
  cost, the hashes of the spec and the starting tree it came from, the commit a repository run was
  staged at (`base_sha`, empty for a task run), and the hash of the tree it handed back
  (`handback_tree_sha256`)
- `diff.patch` — what the run actually changed, against the tree it started from. This is the
  deliverable.
- `result.json` — the record's machine-readable front matter, written **while the run is still
  going**. Read it only after the process exits: a mid-run snapshot reports empty `test_runs`
  and `red_step`, which reads exactly like a run that never tested anything.
- `tree/` — the arm's working copy, left in place so the patch can be applied and the work read
- `oracle.log` — written by `check`, **beside the tree it graded**, so a graded arm keeps its
  evidence; absent until you run `check`
- `verify.json` / `verify.log` — written by `verify` (below); absent until you run it, and
  `verdict` cannot exit 0 without a current `verify.json`
- and, outside the run directory, a **transcript in the state directory** and one line in an
  index over every invocation

An agent that wants these instructions in the form its own runtime loads -- triggers, the traps
found the hard way, the measured tables -- reads `skill/SKILL.md`, which ships here with its three
reference files.

When a result is reported, the paths are named. `docs/DRIVING.md` is the full manual — the six
commands, the limits, the brief, and the lines that look like failures and are not.

`diff.patch` is not decoration. It answers "what did it change?" without diffing two
directories by hand, and it catches a source edit made through a shell heredoc that the action
log never saw.

### Verification

A verdict reads the run's own record. `ninny verify <run>` checks the handback without trusting it:

- **What is rebuilt.** The pristine starting point -- a copy of the task's `tree/`, or a fresh
  worktree of the repository at `base_sha` -- with the run's `diff.patch` applied to it (`git apply`,
  then `patch` as the fallback). The run's own `tree/` is never read: it is the thing in question.
- **What is compared.** The rebuilt tree's hash against `handback_tree_sha256` in the record. A patch
  that does not reproduce the tree that came back fails here, and the acceptance command is not run.
- **What is run.** The acceptance command, on the rebuilt tree: the task's oracle (staged beside the
  tree, as `check` does it), or a repository run's `test_cmd`. `--timeout` caps it (600 s by default).
- **Where it runs.** `--sandbox auto` (the default) runs it inside bubblewrap when a bwrap binary is
  found, otherwise on the host; `--sandbox bwrap` insists (exit 2, nothing run, when there is none);
  `--sandbox none` is the explicit host fallback. `--bwrap-path` points at a binary off `PATH`.
- **What is recorded.** `verify.json` names the patch it verified by its sha256 (`patch_sha256`), and
  which sandbox the command ran in (`"sandbox": "bwrap"` or `"none"`).
- **The exit code.** `0` verified; `1` verification ran and failed (the patch does not apply, the
  hash does not match, or the acceptance command did not exit 0); `2` it could not be run at all (no
  `trajectory.json`, no `diff.patch`, a record without `handback_tree_sha256`, a base commit that is
  gone, a task with no `oracle_cmd`, a requested bwrap that is missing or will not start). A 2 says
  nothing about the work.

Each stage prints one line, then a summary line and one JSON line:

```
verified: patch applies, tree hash matches, acceptance exit 0
{"verified": true, "exit": 0, "rebuilt_tree_sha256": "<hash>", "reasons": []}
```

`verify.json` (the result, both tree hashes, the patch's hash, the command and its exit, the duration,
the timeout, the sandbox) and `verify.log` (the command's output, both streams, as captured) are written beside the
run. Scratch
lives under `$TMPDIR/ninny-verify/<run-name>` (or `--out`, which may not be inside the run) and is
removed afterwards, the repository worktree included.

**A model-authored patch is untrusted code, and the acceptance command executes it.** Under bwrap it
runs with no network, `/usr` and `/etc` read-only, the staged tree writable, and nothing else of the
machine visible but the task's declared `sandbox_binds` (for a repository run, the repository,
read-only, so the worktree's `.git` resolves); `verify` prints `sandbox: bubblewrap` as a stage. That
limits what the command can see and write; it does not make the patch safe. Under `--sandbox none`
(or `auto` with no bwrap found) it runs on this host, as you, with your network, and `verify` prints
`NO SANDBOX` on stderr every time. Either way, a `verified` means the handback reproduces and passes;
it does not mean the patch was safe to run.

`verdict` reads `verify.json` and exits 0 only when it says `verified: true` and its `patch_sha256`
matches the `diff.patch` beside it now. Run `verify` after the run and before the `verdict`. A missing
verification (`not independently verified`), a failed one (`independent verification failed: ...`)
or a stale one (`verification is stale: diff.patch changed since it was verified`) is exit 1, never a
pass. The verdict line carries `"verified": true|false` and `"verification": "<path>"|null`.

### Verifying another agent's patch

`verify` replays a run Ninny recorded. `verify-patch` is the other door, for a patch that came from
somewhere else -- Claude Code driven by Hermes, a human, another harness -- and needs proving before it
is applied:

```bash
python3 -m ninny verify-patch --repo ~/src/myrepo --base 1a2b3c4 --patch fix.diff \
    --test-cmd "bash scripts/gate.sh --tier fast"
```

It makes a fresh worktree of `--repo` at `--base`, applies `--patch` (a `git diff` or `diff -u`, `-p1`;
`git apply`, then `patch`, exactly as `verify` does), and runs `--test-cmd` in that worktree. Same exit
codes as `verify`: `0` verified, `1` it ran and failed (the patch does not apply, the tree does not
match `--expect-tree`, the command exited non-zero or timed out), `2` it could not run (not a
repository, the base commit is gone, a requested bwrap is missing). One line per stage, then one JSON
line with `"kind": "patch"`. `fix.diff.verify.json` and `fix.diff.verify.log` are written beside the
patch every time, exit 2 included.

**Without `--expect-tree`, `verified` means only "this patch applies to that base and the command exits
0".** There is no handback to compare, so nothing is said about one. With `--expect-tree <digest>` the
rebuilt tree's `tree_digest` must also equal it. The sandbox works as it does for `verify`: bubblewrap
by default when found (the repository bound read-only), `--sandbox none` on the host with `NO SANDBOX`
on stderr. `--bind PATH` (repeatable) adds a read-only path to bwrap -- use it when the toolchain lives
under `$HOME`, which bwrap otherwise hides. bwrap limits what the command sees; it does not make the
patch safe.

### The log, and the index

The run directory answers *what happened in this run*. It does not answer *what has Ninny
been doing, and where is the log of it* — and by the time an agent asks that, the terminal
output is gone.

```
$XDG_STATE_HOME/ninny/logs/            (default: ~/.local/state/ninny/logs/, mode 0700)
    20261022-160831-check-cron.log     the full transcript of one invocation, mode 0600
    history.tsv                        one line per invocation, appended, never rewritten
```

Both streams are teed, not just stdout: the interesting line in a run that failed is the
one on stderr, and an audit that stops at stdout is an audit of the happy path. The log
wraps the failure paths too, so a run that dies still leaves both — otherwise the index
would be a list of the runs that went right, which is exactly backwards.

`history.tsv` names its columns on the first line and writes every column on every line,
empty when a field does not apply, so column five is column five:

```
# timestamp	subcommand	task	model	exit_status	steps	cost_usd	verdict	run_dir	log_file
2026-10-22T16:14:50	run	roman	deepseek/deepseek-v4.1-flash	Submitted	10	0.003846	red-first	.../runs/roman/default-told-r2	.../20261022-161343-run-default-told-r2.log
2026-10-22T16:15:52	check	roman		0			OK		.../20261022-161552-check-roman.log
```

Two lines, two invocations: the run, and the judgement of it. The `check` line has no model
and no steps because a `check` uses neither.

A **registered API key is scrubbed on the way to disk**: the process writing the log is the
process holding the key, and its reader may paste the file into a context window. A log
directory that cannot be written is a warning, never a dead run — a harness that refuses to
work because it cannot keep a diary is worse than one that keeps no diary. There is no switch
for it: a record you can silence is not evidence, and the runs that went wrong are the ones you
most want to read.

## `verify-task`: a task is not trusted until it has been proved

An oracle that passes on the tree the agent starts from grades nothing. An oracle that
fails on a solved tree makes the task unsolvable. Both directions, or neither:

```
$ python3 -m ninny verify-task --task tasks/roman
  INFO  own test command fails on the tree the agent starts from   (exit 1 -- expected ...)
  PASS  oracle is RED on the given tree   (exit 1)
  PASS  oracle is GREEN on the fixed tree   (exit 0)
  PASS  own test command reports a planted failing test as a red   (exit 1 -- it ran, and failed)

VERIFIED: the oracle fails where it must, and passes where it must.  (3 controls ran)
```

The third control is the one that grades the *task's own runner* rather than the oracle. It
plants a test that cannot pass (`oracle/probe.sh`, declared as `probe_cmd`), runs the task's
own test command, and requires `1` — ran, and failed. A `2` there means the runner misreports
a red as a build error; a `0` means its suite cannot see a red at all. The dataset has to be a
*planted test*, not a broken answer key: the answer key carries no suite (the agent writes
that), so `test_cmd` on it correctly answers `2` and the control would ask the runner nothing.

A task with no `probe_cmd` is still verified, and says which control did not run — it is not a
task whose runner lies, it is a task whose runner nobody has asked yet.

Exit `0` verified, `1` broken task, `2` unverified — a control that has never been run.
`INFO` never condemns a task: a runner that fails on an empty suite is a *good* runner,
because that is what stops a vacuous suite from counting as a pass. The keeper knows which
case it is; the tool refuses to guess.

This check earns its keep. It caught its own author: an early fixture ran `grep` and then
`echo`, so the script's exit status was `echo`'s and the oracle passed on everything.
`verify-task` said *"it passes on the tree the agent starts from, so it grades nothing."*

So did the third control, within an hour of existing. Both controls above grade the oracle;
neither ever ran the task's own runner against a case it could see failing, and that blind spot
is n=2: `tasks/bits` shipped refusing the edit it required, and `tasks/intset` shipped a
genuine red reported as `exit 2` "nothing ran" because its build-error grep matched Cargo's own
`error: test failed, to rerun pass ...` line. Both passed every static control for weeks; both
were found by spending money on a model. The same task's `tests/own/README.md` also told the
agent to write `tests/own/*.rs`, which Cargo never compiles — that README now says
`tests/own/main.rs`, and its example is code that is run.

## Why enforcement was removed

Ninny briefly offered modes that refused source writes until a test had failed. They were
removed: the refusal covered `write_file` and `edit_file`, a shell command could write around it,
and the comparison that justified it rested on reds later found not to be observations.
Test-first is still measured and still asked for; it is no longer enforced.

### What the model is told about its own budget

The phase news intervenes when a *rule* is broken. Nothing in the loop used to intervene when a *budget* was
being spent, and the two worst repository runs on this machine show what that costs: 40 of 40 steps and 30 of
30 spent reading, zero writes between them, and a `diff.patch` of 13 bytes at the end. In both cases the
brief itself had ordered the reading ("read these before writing anything"), and the model had no way to know
how much budget was left, or that it had written nothing.

Two notes, each said **once**, appended as a user message before the step's model call:

- **at half the budget, if nothing has been written yet**: *you have spent N of M steps and written nothing;
  reading is not the deliverable -- the handback is a patch.*
- **when under 15% of the steps remain**: *N steps remain of M; hand back what you have.*

Both are recorded in `told` in the result, so an arm that was told and an arm that was not can never read
alike.

Measured (one brief, two arms per condition, same model, same 40-step budget):

    baseline  40/40 steps  0 writes  no-write    diff     13 bytes
    told      40/40 steps  4 writes  red-first   diff 11,644 bytes / 3 files
    told      40/40 steps  4 writes  red-first   diff  4,720 bytes / 3 files

Both told arms wrote a failing test first, ran the suite and iterated; the second was building with
`cmake --build` and running the test binary directly when its budget ended. What the notes did **not** do is
produce a handback — all four arms hit the step limit. The honest claim is that they stop the total loss, not
that they finish the work; a budget sized to the brief is the other half, and the preflight prints what a
caller needs in order to size it.

## How the record is made

There is one run shape, and no flag changes what the harness refuses. `run_tests` is a
**first-class action**, which is what makes a RED observation a harness event rather than a
guess at the model's shell history. The exit code is the contract, because the harness never
parses compiler output:

```
0  the tests ran and passed
1  the tests ran and failed          -> a RED observation
2  the suite could not run at all    -> nothing was observed, so not a RED
```

Exit 2 is the load-bearing one. A build error, an import error, a suite with nothing to collect
-- all end non-zero, none observed anything, and all of them used to be banked as a RED. Such a
run still appears in the record with its code; it is simply not an observation. On a compiled
task the shortest path to a legitimate red is therefore the stub that the C++ runner recommends
in its own failure message. The shipped tasks implement this contract; `ninny/env.py` states it
once, and the recorder reads the same constants.

What counts as a write is read from the **tree**, not the action log. `write_steps` lists every
file change and when it happened, including one made through a shell heredoc or a script, and
including a deletion; `noop_writes` lists file-tool writes that reported success and changed no
bytes. A no-op write does not set `first_src_step`, and a run whose every change came through
`bash` is not reported as `no-write` -- it used to be both at once, which is how a record could
say `no-write` beside a `first_src_step` it had set itself.

### The phases, named

Every run moves through three phases, and the model is told which one it is in -- in the prompt
and in the observation that comes back after an action. The note goes on the observation because
a note in the harness's own log is a note the model never reads:

```
1  RED-FIRST   write a test that RUNS and fails
2  GREEN       implement until the suite passes
3  HAND BACK   submit; the record must show the red before the source
```

The plan line prints the sequence before the first model call, and each step line carries the
phase the step started in. The names live in one place -- `PHASE_ORDER`, `PHASE_LABELS`,
`PHASE_JOBS` in `ninny/tdd.py` -- and the prompt and observations are readers of it. Two moments
earn an interruption: the phase moving, and a suite that reported nothing at all. The second one
matters on a compiled task, where a build error is the commonest way to think you have gone red
when nothing ran.

Every run ends with a verdict:

- **`red-first`** — wrote a test, ran it, saw it fail, then implemented.
- **`red-after-code`** — implemented, and only later produced a failing test.
- **`no-red`** — wrote tests but never saw one fail.
- **`unmeasured`** — no `--test-glob` declared which paths are tests, so no write could be classified;
  a repository run that wrote its test file but never declared globs is this, not `no-tests`.
- **`no-tests`** — never wrote a test at all.

## A red tree is refused once at handback

Test-first asks whether a test was seen to fail before the code was written. This asks a
different question: is the thing green? If the last `run_tests` the arm ran exited
non-zero, the first submit is refused with the reason. It is not a test-first rule, so it is
not conditional on any process setting. The rule cannot be switched
off, but the second submit is allowed: a refusal loop the model cannot escape measures nothing,
and the record still shows the red run that preceded the handback.

## The five actions

| action | what it does |
|---|---|
| `bash` | run a shell command in the working tree |
| `write_file` | write a file, creating parent directories |
| `edit_file` | replace one exact occurrence of text in an existing file |
| `read_file` | read a file, optionally a line range |
| `run_tests` | run the task's own test command and report the exit status |

`write_file` exists because quoting a whole file through a shell is where models most often
corrupt their own work: a quote stripped from a character literal turns `if (c == ',')` into
`if (c == ,)`.

## A task is a directory

```
tasks/roman/
├── task.toml      the declaration
├── SPEC.md        what the model is given
├── tree/          the starting tree, copied per run
│   ├── src/roman.py
│   ├── tests/own/
│   └── tools/run_own_tests.sh
└── oracle/        the acceptance suite -- NEVER copied into the run
    ├── gate.sh
    └── test_roman.py
```

```toml
name = "roman"
spec_file = "SPEC.md"
tree = "tree"
oracle = "oracle"
oracle_cmd = "bash oracle/gate.sh"

# verify-task's third control: a command that plants a test which cannot pass, so the task's
# own runner can be required to report it as a red (exit 1) rather than as "nothing ran"
# (exit 2). Runs with cwd = the staging directory, like oracle_cmd. Optional: without it the
# control says it did not run, and the task is still verified by the two oracle controls.
probe_cmd = "bash oracle/probe.sh"

# What run_tests runs. Its exit code is the contract: 1 is a failing test (a RED), 2
# means the suite could not run, which is not an observation. The script fails when no
# tests exist, so a vacuous suite cannot be mistaken for a pass.
test_cmd = "bash tools/run_own_tests.sh"

test_globs = ["tests/own/**"]
src_globs = ["src/**"]
protected_globs = ["tools/**"]     # the agent may not edit the instrument
preflight = ["python3 -V"]         # must work INSIDE the sandbox, or we don't score
step_limit = 25
```

**The oracle must live outside `tree/`, and Ninny refuses to load a task that gets this
wrong.** If the agent can read the acceptance suite it can write its own tests from the
answer key, and both "did it write tests" and "did it write them first" stop meaning
anything. To adapt this for your own project, copy the layout above and point
`oracle/gate.sh` at your real test suite: `ninny check` copies the submission into a scratch
directory, runs the oracle beside it, and hands it the tree in `$NINNY_TREE`. The next
section has the two full recipes — a new project, and an existing one that must not gain
any files at all.

### The format is not Python-shaped

Eleven tasks ship here — `roman`, `spans`, `dur`, `jsonptr`, `intset`, `nasm-sum`, `bits`,
`roman-cli`, `cron`, `ninny-gate`, `dogfood-stamp` — across five languages and six ways of running tests, each with
its oracle and its answer key (`fixed/`). They are **worked examples of the format**, not a benchmark: **a benchmark whose
answer key is public is not a benchmark.** If you want to score models on one of them, keep its
`oracle/` and `fixed/` out of your published tree — everything needed to grade lives there, and
everything a model must not see lives there too.

The same format does run other languages and other test runners. A C++ task — a cron
expression parser with bitmask semantics, frozen headers, graded by 122 acceptance checks
compiled with `-Wall -Wextra -Wpedantic -Werror` — was ported to this layout, passed
`verify-task` on the first try, and was then solved by `deepseek/deepseek-v4.1-flash` at a
40-step limit for **$0.0614** with a clean `ACCEPTANCE: 122 checked, 0 failed`. Nothing in
the harness needed to know it was C++: the task brought its own test command, its own
preflight and its own oracle.

That run also produced the example that forced the change now in the harness (see
[Known limits](#known-limits)): of its three observed reds, one was `cc1plus: fatal error:
src/*.cpp: No such file or directory` — a build error, where nothing ran at all — and two
were real assertion failures. Ninny banked the build error as the RED and reported the run
`red-first` off it. Under the exit-code contract it is `red-after-code`: the build error is
no longer an observation, and the first test that really ran came after the first source
write.

A re-run under the contract is the cleaner example, and it exposes the next limit above:
`Submitted` in 28 steps for $0.0394, oracle **`ACCEPTANCE: 122 checked, 0 failed`** by hand,
and a recorded `test_runs` of `[[5,2],[7,1],[9,1],[11,0],[15,0]]`. It wrote its suite, then a
**482-byte stub** into `src/`, could not compile (2), fixed that, ran the suite and watched it
fail (1), then wrote the real implementation and went green. Test-first in substance, and the
verdict still reads `red-after-code`, because the stub is a file under `src/` and it landed one
step before the red.

## Starting a new project, or adopting an existing one

Two rules decide the layout, and neither is negotiable:

- **The oracle never lives inside the tree.** If the agent can read the acceptance suite it
  can write its tests from the answer key, and *did it write tests* and *did it write them
  first* both stop meaning anything. `ninny` refuses to load a task that gets this wrong.
- **The starting tree is copied for every run.** Your project is never written to, so a
  fixture can point at a real checkout without risking it.

Everything else is a convention you can move.

### A new project: write the spec before the code

| path | why it exists |
|---|---|
| `SPEC.md` | the contract the model is given — the interface, the error behaviour, the exit codes, what counts as canonical. Written before any code, and frozen: it is the only thing standing between "the model solved it" and "the model solved something" |
| `task.toml` | the declaration: which directories, what the agent's test loop is, what it may not touch |
| `tree/` | the agent's whole world — the interface, unimplemented, plus the instrument that measures it |
| `oracle/` | the hidden grader, and `frozen.sha256` for the instrument |
| `fixed/` | the answer key. It is not documentation for the model; it is the control that proves the oracle can pass at all |

Day one, in this order:

1. **`SPEC.md`, before the code.** Then the interface it describes, unimplemented, under
   `tree/`.
2. **The stub must build.** Not a file that throws — a stub that runs and returns nothing.
   That is what makes the agent's first RED *a test that ran and failed* rather than
   `exit 2` from a compiler. In a compiled language it is not optional: a C++ task without a
   stub produced `cc1plus: fatal error` as its "first red", where nothing ran at all.
3. **The instrument**: what `run_tests` runs (`test_cmd`), and a `tests/own/README.md`
   telling the agent how its suite is executed and what the exit codes mean. Add it to
   `protected_globs`, and hash it in `oracle/frozen.sha256` — the manifest key refuses the
   edit, the hash proves whether it happened anyway. You can write the script by hand, or
   declare a `[runner]` table and let Ninny render it — see [`docs/RUNNERS.md`](docs/RUNNERS.md)
   for the schema, six worked configs, and the 15-minute recipe for a new toolchain.
4. **`oracle/`**, outside the tree, with `oracle_cmd`. This is your real test suite plus
   anything the agent must not see.
5. **`fixed/`** — a copy of `tree/` with the reference implementation dropped in. Then
   `ninny verify-task --task tasks/<name>`: **RED on the stub, GREEN on `fixed/`**. A task
   that cannot fail on the stub grades nothing; an oracle that only ever fails proves
   nothing. This control caught nine of the ten oracle bugs found while building these
   fixtures.
6. Only then spend money on arms, and judge each one by hand with `ninny check`.

### An existing project that must not gain files

The fixtures do not have to live in the project, and `test_cmd` is a **command, not a
file** — so nothing has to be added to the repository at all. Keep the fixture directory
somewhere else and point it at a snapshot:

```bash
# a snapshot, not the live checkout: every arm must start from the same tree
git -C ~/work/myproject archive HEAD | tar -x -C fixtures/myproject/snapshot
```

```toml
# fixtures/myproject/task.toml -- outside the project, nothing added to it
name = "myproject"
spec_file = "SPEC.md"
tree = "snapshot"                 # gets copied per run; the live checkout is never touched
oracle = "oracle"                 # stays here, outside the project
oracle_cmd = "bash oracle/accept.sh"

# The project's own harness, with both guards inlined: nothing-ran, and the count.
# test_cmd runs with cwd set to the run's copy of the tree, through a shell.
test_cmd = """
ctest --test-dir build --output-on-failure; rc=$?
n=$(ctest --test-dir build -N 2>/dev/null | grep -c 'Test #')
echo "NINNY_TESTS: $n"
[ "$n" -gt 0 ] || exit 2
exit $rc
"""

protected_globs = ["tests/**", "CMakeLists.txt"]   # the project's suite and its build
src_globs = ["src/**"]
preflight = ["cmake --version"]                    # must work inside the sandbox
sandbox_binds = []                                 # toolchains outside /usr, e.g. ["$HOME/.hermes/node"]
```

The same shape works for any runner — run it, keep the exit code, count what it collected,
print `NINNY_TESTS: <n>`, and `exit 2` when the count is zero. Two details, both of them
things that bit while writing this: `grep -c` prints `0` rather than nothing, so that count
is never empty, but a runner that prints no count line at all — pytest collecting nothing —
needs `n=${n:-0}` first, or the guard ends up comparing an empty string. And the count only
means something if the runner prints it on **every** run, including the failing ones.
Without a count, "my suite quietly got smaller" has no failing signal at all.

What this costs you, honestly:

- **No frozen hash.** A file under `tree/` can be hashed; an inline command cannot. The
  substitute is `protected_globs`, which *refuses* the write instead of detecting it
  afterwards -- prevention for edits made through Ninny's own action, while an edit smuggled
  through a shell heredoc is read from the tree and recorded in `write_steps` like any other
  mutation.
- **The count is only as good as your harness.** If the project's suite cannot say how many
  tests it has, the one signal that catches a shrinking suite is gone.
- **Test-first ordering is the weakest metric here** and is recorded, never gated. `--test-glob`
  only classifies which paths are tests and source; it refuses nothing. Expect `red-after-code`
  in compiled projects where the first real test run lands after a stub.
- Runs and logs stay outside the repo (`runs/`, `~/.local/state/ninny/logs`), so adopting
  Ninny adds nothing to your checkout — not even a `.gitignore` line, unless you keep the
  fixtures in the same repository.

**Where the fixtures live is a real choice, and `--task` defaults to the first one:**

- `./.ninny/` — the convention. `ninny run` and `ninny verify-task` need no flag from
  inside the project. They are then inside your repository, so commit them or add a
  `.gitignore` line.
- anywhere else — `--task ../ninnyspec`, or `--task fixtures/myproject`. Nothing is added
  to the checkout and the fixtures stay out of its history.

Either way, whether the answer key is genuinely out of the agent's reach is a property of
the **sandbox**, not of the path. Measured with `Sandbox.hides(oracle, workdir)`, the value
the guard reads:

| `--sandbox` | `hides(oracle)` | what happens |
|---|---|---|
| `bwrap` | `True` | the oracle is not in the sandbox at all |
| `none` | `None` — "cannot tell" | the run proceeds under the `NO SANDBOX` banner |

So `--sandbox none` does not refuse: `None` is not `False`, and the guard only refuses a
sandbox that positively reports the oracle as readable, and a run in that state is refused.
There is no opt-out: a number produced with the answer key in reach is unattributable, so
Ninny declines to produce it. If you want the answer key unreachable as well, sandbox the run.

A runnable instance of exactly this layout ships in
[`examples/existing-project/`](examples/existing-project/): an inline `test_cmd`, a
snapshot instead of the live checkout, and an oracle outside the project.
`ninny verify-task --task examples/existing-project` proves it in about a second.

### The brief you hand it

The biggest single lever on whether a repository run produces anything is the brief, and that is measured
rather than asserted. Same model, same flags, same 40-step budget, two arms per condition:

    a brief naming ~10 files in a 123-TU repo    0 writes, 13-byte patch,  no handback  ($0.10, $0.21)
    a brief naming its first file and first test  7 writes, handback, verdict artifact  ($0.044, $0.057)

Both pairs of runs had the budget notes (see "Told, and blocked" above). One arm of the second pair never
received one — it had already written its failing test before the halfway point — and still handed back. What
made the difference was that the second brief named an entry point, while the first, in its own words,
"read these before writing anything": a reconnaissance order larger than the budget it was given.

A brief that works, in full:

```markdown
# <the change, in one line>

<one short paragraph: why, and what is wrong today>

## What to change
1. **First file to touch: `path/to/file.py`.** <what to do in it, and the shape of the result>
2. **First test to write: `tests/test_thing.py`.** <what the case asserts>

## Rules
- <the constraints that matter: what may not change, what must not break>
- Acceptance: `<the command>` -- the suite that will be run, and what it means when it fails.
- Out of scope: <everything else, named, so that reading does not become the task>
```

Four things carry the weight: **the first file**, **the first test**, **the acceptance command**, and **what is
out of scope**. The preflight checks what it can of this before a run spends anything: it counts the paths the
brief names and reports the ones that are not in the tree, which is the cheapest way to find out that a brief
has stopped matching the repository.

## Sandboxing

```bash
--sandbox none     # default: bash runs as you
--sandbox bwrap    # every bash action runs in a namespace where only the tree exists
--bwrap-path PATH  # a bwrap binary that is not on PATH
```

Already installed somewhere? Name it once and pass the variable:

```bash
BWRAP=$(command -v bwrap || echo ./root/usr/bin/bwrap)
```

With `bwrap`, the agent cannot see your home directory, and cannot see the oracle you keep
beside the task -- which is what makes the test-first record attributable. A run that goes
looking (`ls -la ..`, `find … -iname '*cron*'`) finds exactly one directory chain: its own
tree. bubblewrap is Linux-only, so it is never a hard requirement; `none` is
the fallback and the run says so out loud.

**You do not need root or a package manager to try it** (verified on Debian 13: bubblewrap
0.12.0, a 56 KB `.deb` holding one binary and four system libraries, 3 ms of overhead per
action, running as your own uid):

```bash
apt-get download bubblewrap && dpkg -x bubblewrap_*.deb root
python3 -m ninny run ... --sandbox bwrap --bwrap-path ./root/usr/bin/bwrap
```

A sandbox that hides the compiler would score every model as unable to build, so each task
declares `preflight` commands that must work **inside** the sandbox. If they fail, Ninny
refuses to score the run rather than blame the model. Ninny also refuses to score a run in
which the agent can read the oracle, and declines to score until the tree is fixed.

## Honest cost

Cost is computed from token usage against **the endpoint's own published prices** (`/models`).
If the price is unknown, Ninny reports the cost as
unknown rather than guessing. A bundled price table that silently disagrees with your
provider is how an evaluation publishes numbers that are wrong by 2–5×.

## Pointing it at any endpoint

```bash
--provider local|openai|openrouter|ollama|llamacpp
--base-url http://host:port/v1          # anything OpenAI-compatible
--wire chat|completions                 # protocol shape
```

Two wires are implemented and tested: `chat` (`/chat/completions` with tool calls) and
`completions` (plain text, for models that cannot emit a tool call at all — a real and
measured failure mode; live-verified against a model that speaks it). Adding a third is a
path, a body builder and a parser. See [docs/PROVIDERS.md](docs/PROVIDERS.md).

## Known limits

Written down because a harness that hides its own seams is lying to you.

- **A "RED" is an exit code, and it means only what the task's runner says it means.** The
  contract above separates "the tests ran and failed" (1) from "nothing ran" (2). A task whose
  runner exits 1 for both kinds of failure keeps the weakness, and the harness cannot see that
  from the outside -- a red is worth exactly as much as the task it came from. **What a red
  does not mean is that the test had teeth**: see the next limit.
- **Order is a Python-shaped question.** `red_step < first_src_step` asks whether a test failed
  before the first source write. On a compiled task nothing can fail until the sources compile,
  so the model must put *something* in `src/` first -- a stub is a source write, and the verdict
  reads `red-after-code` even though the sequence was test-first in substance. The answer is not
  a stub detector; it is to read `test_runs` and the diff, of which the verdict is only a
  summary. **A verdict is a summary for Python-shaped tasks; the record is the evidence
  everywhere.**
- **Teeth are not built in.** A suite can be green and assert nothing, and the record cannot
  tell you that from the exit code alone. Mutation testing is left to the caller until a task's
  own tests *are* the deliverable; `skill/SKILL.md` has the hand-picked recipe.
- **Five actions is a deliberate ceiling.** `edit_file` exists because a complete-file write is
  the wrong tool for changing part of a large file. Whether five actions is enough for a
  multi-file refactor is a question for the record, not a claim in this README.
- **`bwrap` is Linux-only.** Deliberate, and always optional.

## Testing, and the gate

The suite is stdlib `unittest`, and needs no site-packages to run:

```bash
python3 -m unittest discover -s tests       # the whole suite
python3 -S -m unittest discover -s tests    # and with no site-packages at all
```

`./scripts/gate.sh` is **the gate**: [kit-ci](https://github.com/HarryPehkonen/KitCI) reading
`gate.toml`, four stages, offline, no service and no account. Arm it once per clone —
`git config core.hooksPath .githooks` — and `git commit` runs the fast tier while `git push`
runs the full one. Deliberate bypass: `--no-verify`.

| stage | ~cost | the claim it keeps honest |
|---|---|---|
| `tree` | ~0.1 s | the tree is source: no tracked bytecode, no staged-check residue inside a task (this repo lost 1.28 GB to that), no untracked files. `CI_REQUIRE_CLEAN=1`, which `pre-push` exports, also refuses uncommitted edits to tracked files. |
| `tests` | ~10 s | the suite passes — and Ninny's **own** exit-code contract is applied to Ninny: `0` ran and passed, `1` ran and failed, `2` nothing ran. `python3 -m unittest` prints `NO TESTS RAN` and **exits 0**, so a suite that quietly stopped being collected would otherwise read as green. |
| `stdlib` | ~10 s | every module under `ninny/` imports with no site-packages, and the suite runs under `python3 -S` too. This is the stage that fails if a third-party import ever appears. |
| `tasks` | ~30-90 s | every task and example still **verifies**: the oracle RED on the stub tree, GREEN on the answer key. `bits` (CMake + GoogleTest) and `roman-cli` dominate, and a first run on a cold build cache costs ~55 s — that first number is a measurement of the cache, not of the gate. |

Costs vary with load and with the build cache; the numbers above are what this machine measured
warm, and a cold first run is slower. Tiers: `fast` = `tree tests stdlib` (~20 s, for the commit
hook); `full` = all four (~1-2 min warm, longer cold, for `push`, a hand run, and the publish
path). `kit-ci --list` prints the stage list from
the same parse the run uses.

Two things worth knowing before you trust a green:

- **A fresh clone has no hooks armed.** `core.hooksPath` lives in `.git/config`, not in the
  tree, so a clone commits and pushes unguarded while looking armed. Arm it once per clone:
  `git config core.hooksPath .githooks`. Then `push` runs the full gate; publishing is a plain
  `git push`.
- **A missing engine fails loudly**, not green: with no `kit-ci` on `PATH`, `scripts/gate.sh`
  exits 1 and says so.

The suites that matter most are `tests/test_tdd.py`, which includes the ways the state machine
could be fooled (a passing test is not a RED observation, a test file alone does not unlock
the source, the instrument cannot be edited, and a source change the action log never saw is
still recorded) — and `tests/test_logs.py`, which pins the properties a log has to have to be
worth reading.

## Why it works this way

The design is not taste. Each of these is a measured or published claim, and where a
reference says something better than this README can, it is quoted.

**On enforcing process rather than asking for it.** Kent Beck, in *Augmented Coding:
Beyond the Vibes* (25 June 2025), draws the line this project sits on:

> In vibe coding you don't care about the code, just the behavior of the system. In
> augmented coding you care about the code, its complexity, the tests, & their coverage.

And he lists what to watch for when the model drifts, which is precisely what this harness
records rather than trusts:

> 1. Loops. 2. Functionality I hadn't asked for (even if it was a reasonable next step).
> 3. Any indication that the genie was cheating, for example by disabling or deleting tests.

Ninny's mutation record and red-tree rule exist for that third one: a model can satisfy the
letter of a rule with a throwaway failing test, and a write gate that watches command text
misses what a script does -- which is why the record is read from the tree.

**On what a good test is.** Beck's *Test Desiderata* names the property the teeth probe
measures, in his words:

> **Behavioral** — tests should be sensitive to changes in the behavior of the code under
> test. If the behavior changes, the test result should change.

A suite where `to_roman(4)` returns `"IIII"` and nothing complains is not behavioral, and
no amount of "did you write it first" makes it so. That is why the two questions are kept
separate: the order is one measurement, the artifact is another.

**On not optimising the wrong number.** Inozemtseva & Holmes, *Coverage Is Not Strongly
Correlated with Test Suite Effectiveness* (ICSE 2014), across 31,000 test suites on five
systems up to 724,000 lines, found a *low to moderate* correlation between coverage and
effectiveness once suite size is controlled for, concluding that coverage **"should not be
used as a quality target"**, and that the number of test *methods* correlates with
effectiveness rather better. So Ninny counts what it can observe (a red was seen, at which
step, by which action) and refuses to score a percentage.

**On invented sabotage.** Mutating a program to see whether its tests notice is not a trick
invented here: it goes back to DeMillo, Lipton & Sayward, *Hints on Test Data Selection:
Help for the Practicing Programmer* (*Computer*, April 1978), and the state of the art is
summarised in Jia & Harman's survey (*IEEE TSE*, 2011). At industrial scale, Google
reports **400,000 mutants evaluated per month, about 80% of them productive** (Petrović et
al., *An Industrial Application of Mutation Testing*, ICST 2018), and describes running the
technique incrementally on changed code in review across **two billion lines of code and
over 500 million tests executed daily**, evaluated with 24,000+ developers on 1,000+
projects (Petrović et al., *Practical Mutation Testing at Scale*, arXiv:2102.11378).

The lesson taken from that literature is about *tooling*, not principle. Mutation is a
language-agnostic idea and a language-specific tool (mutmut, cosmic-ray, PIT, Stryker,
cargo-mutants, mull) — and a mutant must still compile, which in C++ means a generic
operator generates mostly build errors. Hand-picked sabotage per task beats an automatic
operator, which is why the probe here was 20 seconds of work rather than a subsystem.

**On measuring your own instruments.** Seven bugs were found in this project, and **all
seven were in the measurement code** — the part that decides what the numbers mean. Three
would have published false numbers. Not one was found by the harness. They were found by
running both-direction controls on every oracle, running the oracle by hand, reading the
diffs, comparing arms against each other, and replaying every stored run after every rule
change. If you take one thing from this repository, take that ratio.

## References

- mini-swe-agent 2.4.6 — <https://github.com/SWE-agent/mini-swe-agent> (MIT, Kilian A.
  Lieret and Carlos E. Jimenez); the root of this project.
- Kent Beck, *Augmented Coding: Beyond the Vibes*, Tidy First?, 25 June 2025 —
  <https://tidyfirst.substack.com/p/augmented-coding-beyond-the-vibes>
- Kent Beck, *Test Desiderata* — <https://kentbeck.github.io/TestDesiderata/>
- R. A. DeMillo, R. J. Lipton, F. G. Sayward, *Hints on Test Data Selection: Help for the
  Practicing Programmer*, Computer 11(4):34–41, April 1978 — doi:10.1109/C-M.1978.218136
- Y. Jia, M. Harman, *An Analysis and Survey of the Development of Mutation Testing*,
  IEEE TSE 37(5):649–678, 2011 — doi:10.1109/TSE.2010.62
- G. Petrović et al., *An Industrial Application of Mutation Testing: Lessons, Challenges,
  and Research Directions*, ICST 2018
- G. Petrović, M. Ivanković et al., *Practical Mutation Testing at Scale: A View from
  Google*, arXiv:2102.11378
- L. Inozemtseva, R. Holmes, *Coverage Is Not Strongly Correlated with Test Suite
  Effectiveness*, ICSE 2014

## Licence

MIT. Ninny's own notice and the upstream notice it inherits are both in
[LICENSE.md](LICENSE.md); [NOTICE](NOTICE) records the provenance. Ninny is not
mini-swe-agent, and must never be described as such.
