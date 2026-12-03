# Authoring a task: what it costs, and the traps

Written by the agent that authored five tasks for Ninny (a Python CLI, a C++ CLI built with
CMake, a Node CLI, a Rust crate built with cargo, and an x86-64 assembly program built with
nasm) in a single session, and hit every trap below at least once. It is a record of cost,
not a tutorial: the point is that most of the cost is in the *instrument*, not the project.

## What a task actually is

```
tasks/<name>/
  SPEC.md          what the model is given
  task.toml        the declaration
  tree/            the starting tree, copied per run
  oracle/          the acceptance corpus -- never copied into a run
  fixed/           a COMPLETE tree: the answer key, staged exactly like a submission
```

`ninny verify-task --task tasks/<name>` is the gate on your own work, and it checks the things
nothing else does:

```
INFO  own test command fails on the tree the agent starts from   (exit 2 -- expected ...)
PASS  oracle is RED on the given tree                            (exit 1)
PASS  oracle is GREEN on the fixed tree                          (exit 0)
```

Three controls run when the task ships a `probe.sh`: the third one plants a failing test and
requires the task's *own* runner to report it as exit 1, so a runner that answers 2 for every
red cannot pass unnoticed. Without `probe.sh` the command says that control did not run.

**The two-way oracle control is the whole value.** An oracle that only ever fails proves nothing.
Twice in one session the corpus or the answer key was wrong and the control caught it:

- a property loop fed the parser a *number* because two tables in the corpus had opposite
  field order (`PARSES` is `[text, seconds]`, `FORMATS` is `[seconds, text]`);
- the assembly answer key rejected `0007` because the digit cap counted leading zeros,
  while its own spec said leading zeros are fine.

And `verify-task` itself stopped a broken task reaching a model:

```
FAIL  oracle is GREEN on the fixed tree  (exit 1 -- it does not pass on the known-good
      tree, so the task may be unsolvable)
BROKEN TASK: oracle is GREEN on the fixed tree
```

## The exit-code contract, and why every harness needs its own guard

The runner the task ships (`tools/run_own_tests.sh`) reports one of three things:

| code | meaning |
|---|---|
| `0` | the tests ran and passed |
| `1` | the tests ran and failed -- a RED observation |
| `2` | nothing ran -- nothing was observed, so not a RED |

No toolchain speaks this contract, so the runner is a translator, and **every harness
reports its evidence differently**:

| harness | what exit 1 looks like | what "nothing ran" looks like |
|---|---|---|
| C++ (own harness) | a `CHECK` failure, exit 1 | `cc1plus: fatal error`, or `OWN: 0 checked` |
| Python `unittest` | `FAIL:`/`ERROR:` tracebacks | `Start directory is not importable`, `Ran 0 tests` |
| Node `node --test` | `not ok` lines, exit 1 | a compile error -- but the count **lies** (below) |
| cargo | a failing test -- and a compile error, both as **101** | `test result: ok. 0 passed` |
| shell (nasm task) | a script exiting 1 | `make` failing, or a script exiting 2 |

### Declaring the adapter instead of writing it

The six adapters in this repo used to be hand-written -- 41 to 72 lines each, three to five
hand-rolled `exit 2` guards each -- and every defect of the 2026-10-23 campaign lived in that
layer. A task can now declare its adapter in `task.toml` and let Ninny render the script:

```toml
[runner]
about = "Rust / cargo. tests/own/main.rs is the integration target Cargo discovers."
run = "cargo test --offline --color never"
build_fail = "^error\\[E[0-9]+\\]:|^error: could not compile|^error: expected "
sum = "^test result: .* ([0-9]+) passed;"
```

`ninny runner --task tasks/<name> --write` renders `tools/run_own_tests.sh` into **both** `tree/`
and `fixed/`; `--check` fails when either differs from the config. See
[`RUNNERS.md`](RUNNERS.md) for the schema, the six configs, the recorded transcripts that justify
each rule, and the 15-minute recipe for a project Ninny has never seen. A task without a
`[runner]` table keeps its hand-written script.

Two traps are worth their own headings.

**Node counts the FILE as a test.** A test file containing no `test()` at all reports
`# tests 1, # pass 1`, exit 0 -- a green run that asserted nothing. What cannot be faked is
TAP's nesting: a case that ran appears as an *indented* `ok N - <name>` inside its file's
subtest. Pin the reporter (`--test-reporter=tap`) and count those lines, not the summary:

```sh
n=$(printf '%s\n' "$out" | grep -cE '^ +(not )?ok [0-9]+ - ')
```

This also caught a Node whose *default* reporter is not TAP at all: with no `# tests N`
line to match, a passing suite was reported as "nothing ran". Version-dependent text is a
bad basis for a contract; TAP's structure is a good one.

**cargo exits 101 for both a compile error and a failing test**, so passing its status
through would bank a build error as a RED. The runner separates them -- `error[E...]` means
nothing ran (2), anything else non-zero means tests failed (1) -- and sums `N passed`
across targets, because `0 passed` is a green run.

## The oracle grades the implementation

`oracle_gate = "implementation"`, and it is the only value the loader accepts. Stated in every
`task.toml` so the standard is visible instead of inferred, and refused at load time so a task
cannot quietly declare the other one.

An oracle **may** drive the submission with a corpus of its own -- `accept.sh` plus a frozen
acceptance suite, compiled or run against the submission's code. That is what decides whether a
run was any good, and it is the only thing that does.

An oracle **may not** gate acceptance on the submission's own test files passing. Once a suite
has gone red the seal forbids repairing it, so a model that wrote one wrong assertion -- a
boundary guard, say -- can never reach green again however right its implementation is. Three
live `bits` arms failed acceptance exactly that way, with an implementation the corpus passed.
If you want to know how the handback looked, **record** the shipped suite's colour with a line a
reader can grep:

```
note "shipped suite: builds, does not pass"
```

A gate the harness itself blocks is a trap, not a standard.

## Other traps, each hit once

- **`oracle = "oracle"` must be in `task.toml`.** Without it the oracle directory is not
  staged and `verify-task` exits **127** with no explanation of why. The only signal is the
  number. (Say *"no oracle declared"* instead: recorded as a gap, below.)
- **`fixed/` must be a complete tree**, not just the answer file. The harness copies that
  directory *as* the tree, so a `fixed/` holding only `src/answer.py` is a tree with no
  runner, no build files, and no tests.
- **A test write must land in `test_globs`.** In the Rust task, unit tests inside
  `src/lib.rs` do run under `cargo test`, but they are in `src/`, so the record never counts
  them as a test the agent wrote. The spec has to say where tests belong.
- **Ship a stub that builds.** A 25-line stub that compiles and exits 0 makes a real **RED**
  reachable in a compiled language: the first own-test run is a test that *ran* and failed
  rather than a build error. It does **not** make `red-first` reachable -- the stub is a file
  under `src/`, so it lands before the red and the verdict is `red-after-code`. That is the
  honest result for a compiled task; do not "fix" it by removing the stub.
- **A task whose toolchain lives outside `/usr` is refused, correctly.** `node` at
  `~/.local/bin/node` is invisible inside the sandbox, and the run stops before any model
  call:

  ```
  preflight FAIL node --version   bash: line 1: node: command not found
  ninny: a preflight command does not work inside the sandbox. Refusing to score this run:
  a sandbox that hides the toolchain would blame the model for it.
  ```

  A task now declares what it needs: `sandbox_binds = ["/opt/node"]`, printed in the plan
  line so the record says what the run could see. **Bind the whole prefix**: binding
  `~/.local/bin` alone gave a working `node` and an `npm` that silently printed nothing,
  because npm is a symlink into `~/.local/lib/node_modules`.
- **The oracle runs on the host, outside the sandbox.** Its toolchain is therefore not
  necessarily the agent's: the Node task's runs see the distro `node` 20 because that is
  what `/usr` holds, while the oracle uses whatever is first on the host's `PATH`. Worth
  knowing when a language's behaviour is version-sensitive.
- **There is no `--tdd` flag any more.** A script that still passes one dies at argument
  parsing before any model call and costs nothing.
- **A refused run costs no money.** Preflight runs *inside* the sandbox before the first
  model call, which is why a toolchain mistake is a refusal rather than a wasted arm.
- **A planted test must match the runner's own discovery rule, or it never runs.** The first
  version of `roman`'s probe wrote `tests/own/probe_test.py`; unittest's default pattern is
  `test*.py`, so the suite correctly found nothing and the control failed with "exit 2". The
  probe's file name is part of the task's contract. **Hit again in Node** (`jsonptr`): the pattern
  there is the opposite way round -- `tests/own/*.test.js` -- so `test_probe.js` is invisible
  while `probe.test.js` is found. The lesson generalises: read the `require` key in the `[runner]`
  block, because that, and not the language, is what decides whether the planted test runs. It
  matters more than it looks: a control that fails for a scaffolding reason is indistinguishable
  from a runner that misreports a red, which is the one defect these controls exist to catch.
- **A README may not promise a discovery rule the toolchain does not have.** `tasks/intset`
  told the agent to write `tests/own/*.rs`, and Cargo only autodiscovers `tests/*.rs` and
  `tests/*/main.rs`. Measured: `tests/own/merging.rs` left the suite at `exit 2` "0 passed",
  while `tests/own/main.rs` produced a real red. An agent following that README literally
  cannot bank a red, so under the old `enforce` mode the task was unsolvable. The README now names
  `main.rs` and explains `mod`, and its example is code that is run.
- **`fixed/` has to be changed with `tree/`.** Every frozen file the tree carries lives in
  `fixed/` too, so a correction applied to one without the other makes the answer key fail its
  own frozen check. The two-way control caught exactly this within a minute: *"oracle is GREEN
  on the fixed tree"* FAILED, because the answer key still held the old runner.
- **An empty frozen manifest is a vacuous pass.** `frozen.sha256` emptied by a stray redirect
  makes the oracle's `while read` loop run zero times, and it still printed *"every frozen file
  is unchanged"*. The manifest is now required to list at least one file.

## What was easy

Worth recording, because it is most of the surface: `ninny run` with a task and a model;
`ninny verify-task`; `ninny check` on a finished tree; four artifacts per run (record, diff,
oracle log, durable log/index); per-arm names and `_open_unique`; the oracle being staged
*outside* the tree so the agent cannot read it; and the preflight refusal. Nothing needed to
be explained twice.

## Gaps this campaign found (still open)

1. **The reported test count is not recorded as a number.** The count appears in observation
   text only, so "my suite quietly got smaller" is invisible in the record -- exactly the
   CMake-explicit-test-list trap, and the Node file-counting trap, in a form a reader can
   see. Proposed: each runner prints `NINNY_TESTS: <n>` and the record stores it.
2. **`verify-task` exit 127 gives no reason.** It should say the manifest declares no
   `oracle`.
3. **`verify-task` treats an empty starting suite as INFO, not as a check.** A runner that
   exits *0* on a tree with no tests at all is a broken runner, and that is decidable
   generically -- it should FAIL rather than INFO.
4. **The same authoring cost repeats per language**: every new harness needs its own
   vacuous-count and build-error guard, written by hand and controlled by hand. The C++
   harness task is the cheapest of the five; assembly is the most expensive, because the
   test harness itself has to be invented and specified.
