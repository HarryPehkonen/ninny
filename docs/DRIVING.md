# Driving Ninny

This is the manual for the tool, written so that a clone of this repository and a Python
interpreter are the whole requirement. If you are an agent being pointed at this file: the
short version is `doctor`, `verify-task`, `run`, `verify`, `verdict`, and the exit codes are the API;
`verify-patch` is the same check for a patch Ninny did not produce.
`verify` comes after the run and before the verdict: a `verdict` with no current `verify.json` is
exit 1, never a pass.

Nothing here needs installing. Ninny imports only the standard library.

```bash
git clone https://github.com/HarryPehkonen/ninny && cd ninny
python3 -m ninny doctor
```

## What you need

- **Python 3.11 or newer.** `python3 -m ninny` from the checkout. If that works, you are done;
  there is no second step. If you prefer a command on your PATH, `uvx --from . ninny …` or
  `uv tool install git+https://github.com/HarryPehkonen/ninny` both work against the same code.
- **A model.** Any OpenAI-compatible endpoint. `--provider` defaults to `local`, which means
  `http://127.0.0.1:8645/v1` and the API key in `NINNY_API_KEY`; `--base-url`
  override both, and `--provider openai|openrouter|ollama|llamacpp` pick a preset whose key
  comes from that provider's own environment variable. `python3 -m ninny doctor` prints the
  endpoint actually in use. **The model ids are whatever that endpoint serves** -- `curl -s
  "$BASE/models"` lists them with their pricing, and `doctor` reports how many there are. There is
  no `ninny models` command; a reader with only this clone would have to guess one without this
  line, which is why it is a line.
- **Bubblewrap, optional but recommended.** Scored runs should be sandboxed, so that the model
  cannot read the oracle that grades it. On most distributions `bwrap` is a package
  (`apt install bubblewrap`); without root, `apt-get download bubblewrap && dpkg -x bubblewrap_*.deb root`
  gives you `./root/usr/bin/bwrap`. Pass wherever it landed:

  ```bash
  BWRAP=$(command -v bwrap || echo ./root/usr/bin/bwrap)
  ```

  With the distribution package the binary is usually `/usr/bin/bwrap`; `command -v bwrap`
  answers it either way. A run without a sandbox is still a run, but the number it produces is not attributable,
  because the answer was inside the tree the whole time. Ninny says so when it starts.

## The seven commands

```bash
python3 -m ninny doctor                        # what this machine can do, and where the model is
python3 -m ninny verify-task --task tasks/roman   # prove a task grades correctly before spending money
python3 -m ninny run --task tasks/roman --model <model-id> \
    --sandbox bwrap --bwrap-path "$BWRAP" --steps 40 --name arm1
python3 -m ninny check --task tasks/roman --tree runs/roman/arm1/tree   # grade the ARTIFACT against the oracle
python3 -m ninny verify runs/roman/arm1        # REBUILD the handback, then run acceptance: 0 verified | 1 failed | 2 cannot verify
python3 -m ninny verdict runs/roman/arm1       # grade the HANDBACK: 0 artifact | 1 unproven | 2 nothing
python3 -m ninny verify-patch --repo R --base SHA --patch fix.diff --test-cmd CMD
                                               # someone else's patch: applies to SHA + CMD passes? 0 | 1 | 2
```

The order matters. `verify` writes `verify.json` beside the run, naming the `diff.patch` it verified by
its sha256; `verdict` reads it. `verdict` exits 0 only when the record is complete **and** a current
`verify.json` says the handback reproduces from its starting tree and the acceptance command passed on
the rebuild. No `verify.json` (`not independently verified`), a failed one (`independent verification
failed: ...`) or one written for a different `diff.patch` (`verification is stale`) is exit 1 with that
reason -- an `artifact` the record alone vouches for is `unproven` by construction. The line carries
`"verified": true|false` and `"verification": "<path to verify.json>"|null`.

`verify` runs the patch's code inside bubblewrap when a bwrap binary is found (`--sandbox auto`, the
default); `--sandbox none` is the explicit host fallback, runs it as you, and prints `NO SANDBOX` on
stderr every time. `verify.json` records which one ran. bwrap limits what the command can see and
write; it does not make the patch safe. A `verified` means the handback reproduces and passes, not that
the patch was safe to run.

`verdict` and `check` are different questions and both work on either door. `verdict` reads the
run's own record and its `verify.json`, and asks whether the delegate handed back something that can
be applied and believed. `check` runs the task's oracle against the tree the arm left in the run
directory. Because `verdict` 0 requires a passing `verify` -- the acceptance command run on a tree
rebuilt from the patch -- a 0 already includes an acceptance pass on the rebuild; `check` remains the
reading of the arm's own `tree/`. Read them together:

| `verdict` | `check` | what it means |
| --- | --- | --- |
| 0 `artifact` (`verified: true`) | 0 `GATE PASSED` | a complete record, a handback that reproduces and passes acceptance -- the strongest reading available |
| 0 `artifact` (`verified: true`) | non-zero | the rebuild passed but the run's `tree/` does not: the tree was changed after handback, or the oracle is not deterministic. Investigate before applying |
| 1 `unproven`, `not independently verified` / `stale` | any | run `ninny verify <run>` (again), then `verdict` again |
| 1 `unproven`, `independent verification failed` | any | the patch does not reproduce the handback, or acceptance failed on the rebuild |
| 1 `unproven`, a record reason | 0 | the right artifact from a process the record cannot vouch for (no red, no suite run) |
| 2 `nothing` | any | nothing was handed back |

## Two doors

**A task** (`--task`, a fixture with a frozen spec and an oracle) is a benchmark: the order of
the work and the artifact are both graded, and `verify-task` has already proved the task
discriminates.

**Your repository** (`--repo`) is the same loop pointed at a working copy:

```bash
python3 -m ninny run --repo ~/src/myrepo \
    --prompt-file brief.md \
    --test-cmd "bash scripts/gate.sh --tier fast" \
    --sandbox bwrap --bwrap-path "$BWRAP" --name myrepo-1
```

**Declare as the cheap check the fastest command that can FAIL for the reason the run is graded on.**
Measured 2026-11-02: a repository run declared its own unit tests as the check (0.3 s) while its
acceptance command was a different command (1.1 s). The check went red for eight writes for a reason the
delegate had invented, then green while the artifact regressed -- and the criterion was never run by
anyone until the harness ran it at the limit. The preflight now times both and says when they differ,
because both numbers existed one line apart the whole time.

`--check-cmd` declares a cheap check for a repository run -- a build, a compile -- which the harness
runs, along with `--test-cmd`, if the run ends at the step limit. On a C++ project an incremental build
costs seconds against minutes for a full gate, which is what makes it worth declaring. A task declares
the same thing as `[runner] build`.

Staging is a `git worktree` at HEAD, so your checkout is untouched and the run is isolated; the
main repository is bound into the sandbox read-only so that git works inside. `--test-cmd` is
required and never guessed, and `--prompt`, `--prompt-file` (or `--prompt "one line"`) supplies
the brief. `--test-glob` (repeatable) declares which paths are tests; it only classifies
writes for the record. Without it no write can be labelled test or source, and the verdict says
`unmeasured` rather than `no-tests`.

Every run has one shape: nothing is refused to order the work, and the prompt says so. The only
refusals are the instrument's own paths (`--protected-glob`) and a submit on a tree whose last
observed suite run was red, once.

## The exit-code contract

This is the whole reason a record is worth reading. A suite's exit code says which of three
things happened, and Ninny never parses output to guess:

```
0  the tests ran and passed
1  the tests ran and failed        -> a RED observation
2  the suite could not run at all  -> nothing was observed, so it is not a red
```

`126`/`127` (the shell's "not executable" / "not found") mean the same as 2: nothing ran. A
task whose runner cannot tell a build error from a failing test cannot produce a trustworthy
red, and the report says so rather than counting it. This is also why `verify-task` exists and
has three controls, not two: the oracle must be RED on the tree an agent starts from, GREEN on
the answer key, and the task's own runner must report a planted failing test as exit 1.

## The limits, all adjustable

| flag | what it caps | default |
| --- | --- | --- |
| `--steps N` | model turns | the task's, or 60 in repo mode |
| `--timeout N` | one bash action | `max(120, the declared suite timeout)` |
| `--test-timeout N` | the repo's own suite | 600 |
| `--cost-limit` | not enforced, recorded only | -- |

An explicit `--timeout` always wins over the floor. A run that ends at `StepLimit` ended
because it ran out of turns, not because anything crashed -- `--steps` is usually the dial to
reach for.

## The brief is the primary lever

Measured, two arms per condition, one model, same flags:

```
brief naming ~10 files, ordering the reading     0 writes, 13-byte patch, no handback   $0.100 / $0.212
brief naming ~10 files + budget notes            4 writes, red-first, no handback      $0.097 / $0.114
brief naming its first file and first test       8 and 6 writes, BOTH SUBMITTED        $0.057 / $0.044
    (the same, on a repository we own)
```

The last row's arms came back graded `artifact` at half the cost of the runs that failed, and
one of them never received a budget note, because it had already written a failing test before
the note fires. **The brief, not the advice, is what makes a repository run produce a
handback.** A brief that orders reconnaissance instead of naming an entry point spends the
whole budget reading -- in the first row above, on a 123-translation-unit repository, that was
forty steps and nothing written.

A brief that works names four things: **the first file to touch, the first test to write, the
acceptance command, and what is out of scope.** The template is in the README under
"The brief you hand it". Before a run spends anything, the preflight counts the paths the brief
names and reports the ones that are not in the tree -- the cheapest way to learn that a brief
has stopped matching the repository.

## What a finished run leaves behind

Everything is under `runs/<subject>/<arm>/`:

- `trajectory.json`, `trajectory.md` -- the record: every step, the verdict word, `red_step`,
  `first_src_step`, `write_steps`, `noop_writes`, `told`, `test_runs`, `harness_runs`,
  `suite_frozen_since_red`, the diff stat, the cost, and the spec/tree
  hashes the run started from. `write_steps` is read from the tree -- a shell write and a
  deletion count, a write that changed nothing does not -- so it names what was mutated, not
  what a tool claimed.
- `diff.patch` -- what changed, against the commit the run was staged at. This is the
  deliverable.
- `result.json` -- the record's machine-readable front matter, written INCREMENTALLY while the
  run is still going.
- `oracle.log` -- written by `check`, beside the tree it graded.
- `verify.json` -- written by `verify`: `verified`, `exit`, `reasons`, `expected_tree_sha256` (from the
  record), `rebuilt_tree_sha256`, `patch_sha256`, `command`, `command_exit`, `duration_s`,
  `verified_at`, `timeout`, `sandbox` (`"bwrap"` or `"none"`: where the acceptance command ran).
  Rewritten on every verification, together with
- `verify.log` -- the acceptance command's output, both streams, exactly as captured; empty when no
  command ran (the patch did not apply, or the hashes did not match).
- `base_sha` and `handback_tree_sha256` in the record's `run` block -- the commit a repository run was
  staged at (empty for a task run) and the hash of the tree it handed back, which is what `verify`
  rebuilds against. `result.json` does not carry them.
- `checks` in the record -- the declared cheap check, run on the harness's own initiative after every
  write that landed: `[step, exit, seconds]`. The same line the delegate was shown, so the record and
  the model can never disagree about what the tree was doing.
- `limit_runs` in the record -- what the harness ran *after* a run died at the step limit:
  `[step, kind, exit, seconds]`, with `kind` either `check` (the declared cheap check) or `suite`
  (the acceptance command). A run that ends at the limit produced a patch nobody can judge, so the
  record says whether the tree builds and what the suite answered, in the same exit-code contract as
  everything else. Nothing about the run changes; it is already over.
- `tree/` -- the arm's working copy, left in place so the patch can be applied and the work
  inspected.
- plus a durable transcript and one appended line in the index at
  `$XDG_STATE_HOME/ninny/logs/history.tsv` (default `~/.local/state/ninny/logs`; there is no way to
  turn both off, in which case nothing is created at all).

**Read `result.json` only after the process has exited.** Because it is written as the run goes,
a snapshot taken mid-run reports empty `test_runs` and `red_step` -- which reads exactly like a
run that never tested anything. That mistake has produced a wrong verdict twice. Mid-run, read
the console line or the durable log; when the run is over, read the record.

## Three things that look like failures and are not

- **`the suite was stale at handback; harness ran it -> exit 0`** -- the handback rule working.
  The model wrote after its last suite run, so the harness ran the suite itself and allowed the
  submit on the strength of that green, rather than refusing on a stale result.
- **`refused: write_file: tools/gate.sh`** -- the protected-path rule. The instrument is not
  the work; the refusal names the path, and the run continues.
- **`at the limit, check: 0` / `at the limit, suite: 1`** -- not failures, an observation: the run
  ended at the step limit, so the harness ran the declared cheap check and the acceptance command in
  the tree the arm left behind and recorded both exit codes. `check` 0 with `suite` 1 means the tree
  builds and its tests fail, which is a different and much more useful fact than "nothing back".
- **`no-write`** in a record -- the run produced nothing at all. That is a weaker and more
  specific fact than "the tests were not run", and the record keeps the two apart:
  `writes=0` is the number to look at.

## What this assumes

Written down because a reader deserves to know where the edges are, and because three of these have
already produced surprises.

**A task run assumes nothing but a shell and Python.** The fixture is in the repository, the commands
come from `task.toml`, and nothing touches git.

**A repository run assumes git.** Staging is a `git worktree` at HEAD, so the path must be a git working
tree with at least one commit and `git` must be on PATH. Nothing is ever committed and your branch is
never moved, but your `.git` does gain a worktree registration, the patch is `git diff --cached` inside
that disposable worktree, and `git add -A` runs there -- which respects `.gitignore`, so build residue
stays out of the patch.

Which means **worktrees accumulate**: every `--repo` run leaves one and nothing prunes them. `git -C
<repo> worktree list` shows them, and `git -C <repo> worktree prune` is the cleanup once the arm's
directory is gone. An arm's `tree/` is where its patch came from, so prune only what you have finished
judging.

**The live repository is bound read-only into the sandbox.** A worktree's `.git` is a FILE pointing at
the main repository, so without that bind git inside the sandbox reports "not a git repository". The
consequence is worth knowing: a sandboxed delegate can READ the live checkout. One arm used that to find
its brief already implemented, in a commit its worktree did not have.

**Both doors assume a POSIX shell.** Every declared command -- the acceptance command, the cheap check,
the probe, the oracle -- is run through the shell (`shell=True`), with the working directory set to the
tree. It must be a shell string.

**A run assumes its tree is still there at the end.** If it has been pruned away the observation records
exit 126 rather than failing, or quietly succeeding.

**The cheap check runs after every write, and reports nothing but an exit code.** A delegate pays a
step and its tokens to learn what a compiler says; the harness pays seconds and none, which measured on
a 126-translation-unit repository is 4 s against the 120 s an acceptance command costs. Four of the
tasks shipped here declare a `build`, so they get the signal for free. There is no output parsing, no
error-message matching and no language in it: the meaning of the number is the exit-code table, the same
table for every toolchain.

**Nothing assumes a language.** The commands are declared, the exit-code contract is the only thing
Ninny reads, and a toolchain with no cheap check declares none.

## `check` works on both doors

`check --task <task> --tree <tree>` runs a task's oracle. A repository has no oracle, so
`check --repo <path> --test-cmd "<cmd>" --tree <tree>` re-runs the command the run was graded on, in the
tree it left behind, and reports the same contract: `GATE PASSED`, `GATE FAILED`, or `NOTHING OBSERVED`
with exit 2. It and `verify` are the independent validations a repository artifact gets -- `verdict`
grades the handback, and its 0 requires a current, passing `verify.json`.

## `verify` rebuilds the handback

`verify <run>` takes the pristine start -- a copy of the task's `tree/`, or a worktree of the
repository at `base_sha` -- applies `diff.patch`, requires the rebuilt tree's hash to equal
`handback_tree_sha256`, and only then runs the acceptance command there: the task's oracle, or the
repository run's `test_cmd`, capped by `--timeout` (600 s). Scratch goes under
`$TMPDIR/ninny-verify/<run-name>` or `--out`, never inside the run, and is removed afterwards.

```
0  verified: the patch applies, the hashes match, the acceptance command exited 0
1  verification ran and failed: the patch does not apply, the hashes differ, or acceptance was non-zero
2  cannot verify: no trajectory.json or diff.patch, no handback_tree_sha256, the base commit is gone,
   the task declares no oracle_cmd, or a requested bwrap is missing or will not start -- nothing was
   learned about the work
```

It prints one line per stage, a summary line, and a final JSON line
(`verified`, `exit`, `rebuilt_tree_sha256`, `reasons`). The acceptance command executes model-authored
code. `--sandbox auto` (the default) runs it inside bubblewrap when a bwrap binary is found -- no
network, the task's `sandbox_binds` (or, for a repository run, the repository) read-only, the staged
tree writable -- and prints a `sandbox: bubblewrap` stage; `--sandbox bwrap` refuses with exit 2,
running nothing, when there is no binary (`--bwrap-path` names one off `PATH`). `--sandbox none`, or
`auto` with no bwrap, runs it **on the host, as you**, and `verify` says `NO SANDBOX` on stderr each
time. bwrap limits what the command can see and write; it does not make the patch safe. `verify.json`
records `"sandbox": "bwrap"|"none"` and the sha256 of the `diff.patch` it verified (`patch_sha256`); `verdict` reads
it and exits 0 only when it says `verified: true` for the patch beside it now. A missing, failed or stale
verification is exit 1, never a pass -- so run `verify` after the run and before the `verdict`.

## `verify-patch` verifies a patch Ninny did not produce

```bash
python3 -m ninny verify-patch --repo PATH --base SHA --patch FILE --test-cmd CMD \
    [--expect-tree DIGEST] [--timeout N] [--out PATH] [--record DIR] \
    [--sandbox auto|none|bwrap] [--bwrap-path PATH] [--bind PATH]
```

No run record, no model, no `trajectory.json`: a repository, a base commit, a unified diff against it
(`git diff` or `diff -u`, applied `-p1`), and the acceptance command. It makes a worktree of `--repo`
at `--base` under `$TMPDIR/ninny-verify-patch/<patch-stem>` (or `--out`, which may be neither inside
the repository nor in the patch's directory), applies the patch the way `verify` does, compares the
rebuilt tree with `--expect-tree` when one is given, runs `--test-cmd` in the worktree, and removes the
worktree afterwards (a failed removal is a stage note, never a failed verification).

| exit | meaning |
| --- | --- |
| 0 | verified: the patch applies to `--base`, the tree matches `--expect-tree` if one was given, and `--test-cmd` exited 0 |
| 1 | ran and failed: `patch does not apply`, `rebuilt tree does not match --expect-tree`, `acceptance command exited N`, or `acceptance command timed out after Ns` |
| 2 | could not run: `not a git repository: <path>`, `base commit unavailable: <base>`, no such patch file, or a requested bwrap that is missing or will not start -- nothing was learned about the patch |

Without `--expect-tree`, `verified` means "applies to the base and the command exits 0" and nothing
about any handback. The records are `<patch>.verify.json` (`kind: "patch"`, `verified`, `exit`,
`reasons`, `repo`, `base_sha` as a full sha, `patch_sha256`, `tree_sha256`, `expected_tree_sha256`,
`command`, `command_exit`, `sandbox`, `stages`, `verified_at`, `timeout`, `record`) and
`<patch>.verify.log` (both streams of the command), written beside the patch -- or in `--record DIR` --
on every outcome, exit 2 included. The last stdout line is one JSON object with `kind`, `verified`,
`exit`, `repo`, `base_sha`, `patch_sha256`, `tree_sha256`, `command`, `command_exit`, `sandbox` and
`reasons`.

The sandbox is resolved exactly as for `verify`, before anything is copied: bubblewrap by default when
found, with the repository bound read-only so the worktree's `.git` resolves; `--sandbox bwrap` with no
binary is exit 2 and runs nothing; `--sandbox none` runs the command on the host, as you, and prints
`NO SANDBOX`. `--bind PATH` (repeatable) adds a read-only path to bwrap for a toolchain installed under
`$HOME`, which bwrap otherwise hides. bwrap limits what the command can see and write; it does not make
the patch safe.

## Reproducing a number

`spec_sha256` and `tree_sha256` in the record pin the exact inputs, and the oracle is
deterministic, so a graded arm can be re-checked at any time -- `check` will write the same
`oracle.log` again. A number without its hashes is not a result.

## Where to look next

- `README.md` -- what Ninny is, why it works this way, and the measured tables behind it.
- `docs/AUTHORING-TASKS.md` -- writing a task: `task.toml`, the oracle, the runner, the rules
  that are enforced rather than advised.
- `docs/RUNNERS.md` -- the runner conventions for each language, and the failure that made each
  rule.
- `docs/PROVIDERS.md` -- the endpoint seam.
- `docs/LESSONS.md` -- every lesson the project paid for, including the ones that were bugs in
  the harness rather than in a model.
