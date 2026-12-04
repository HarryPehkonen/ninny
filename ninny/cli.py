"""The command line.

    ninny run         [--task TASK] --model MODEL [options]  one model, one task
    ninny check       [--task TASK] --tree TREE              run the oracle, outside the tree
    ninny verify-task [--task TASK] [--fixed TREE]           prove the task grades correctly
    ninny verify      RUN [--sandbox auto|none|bwrap]        rebuild a handback, run its acceptance
    ninny verify-patch --repo R --base SHA --patch F --test-cmd C
                                                             verify a patch Ninny did not produce
    ninny doctor                                             what this machine can do

`--task` defaults to `./.ninny`, so a project that keeps its fixtures there needs no flag.

Nothing here runs the oracle as part of a run. Deciding whether a submission is
correct is the keeper's job and is done by hand, per run: an evaluation whose
harness grades its own subject is not an evaluation. `verify-task` is the keeper
checking the *task*, deliberately, before any money is spent on it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import shlex
import sys
import tempfile
import time
from pathlib import Path

from ninny import UPSTREAM, UPSTREAM_URL, __version__, logs, verdict
from ninny.agent import Agent
from ninny.artifacts import write_diff
from ninny.config import ConfigError, bash_timeout_for, load_task, repo_task
from ninny.runner import task_check_cmd
from ninny.env import Environment
from ninny.model import PROVIDERS, ModelClient, ModelError
from ninny.pricing import Pricing
from ninny.sandbox import SandboxError, build_sandbox, child_env, find_bwrap
from ninny.tdd import TDDPolicy, phases_line, run_one


# ------------------------------------------------------------------------ run
DEFAULT_TASK_DIR = ".ninny"


def repo_prompt(args: argparse.Namespace) -> str:
    """What to work on, from `--prompt` or `--prompt-file`.

    Required and not defaulted: a repository has no SPEC.md to stand in for it.
    """
    if args.prompt and args.prompt_file:
        raise ConfigError("--prompt and --prompt-file both given; pass one of them")
    if args.prompt_file:
        path = Path(args.prompt_file).expanduser()
        if not path.is_file():
            raise ConfigError(f"no such prompt file: {path}")
        return path.read_text()
    if not args.prompt:
        raise ConfigError(
            "repo mode needs --prompt TEXT or --prompt-file PATH: the prompt is the task, and "
            "there is no SPEC.md in a repository to read it from."
        )
    return args.prompt


def stage_worktree(repo: Path, workdir: Path) -> str:
    """A working copy of the repository at HEAD.

    A worktree rather than a copy: the run is isolated, `diff.patch` is then the run's own work,
    and the repository's own gate can run because git resolves through the main repository --
    which is why `repo_task` binds that path into the sandbox read-only. Measured: without the
    bind, git inside bwrap reports "not a git repository"; with it, status/diff/log work and
    add/commit fail cleanly against the read-only bind.
    """
    workdir.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--detach", str(workdir), "HEAD"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise ConfigError(f"could not stage a worktree of {repo}: {proc.stderr.strip()[:200]}")
    # Return the commit it was staged at: that is the only correct basis for the run's patch,
    # because the live tree moves while a run is going and this one does not.
    return subprocess.run(["git", "-C", str(workdir), "rev-parse", "HEAD"],
                          capture_output=True, text=True, check=True).stdout.strip()


def write_worktree_diff(worktree: Path, base: str, out_path: Path) -> str:
    """The run's own work: `git diff` in the worktree against the commit it was staged at.

    Not a comparison against the live tree. A worktree is pinned to a commit that does not move
    while a run is going, and the live tree does move: a commit landing mid-run reads as the
    delegate having deleted it, and every gitignored file present on disk but absent from a fresh
    checkout reads as another deletion. Measured on the first repository run -- 30.8 MB, 2,224
    file headers, 482,462 removed lines -- for a change of ten lines.

    Staged first, because `git diff` alone misses a file the delegate created, which is usually
    the point: a new test file. `git add -A` respects .gitignore, so build residue stays out. The
    index it writes belongs to a disposable worktree.
    """
    staged = subprocess.run(["git", "-C", str(worktree), "add", "-A"],
                            capture_output=True, text=True)
    if staged.returncode != 0:
        raise ConfigError(f"could not stage the worktree: {staged.stderr.strip()[:200]}")
    diff = subprocess.run(["git", "-C", str(worktree), "diff", "--cached", "--binary", base],
                          capture_output=True, text=True)
    if diff.returncode != 0:
        raise ConfigError(f"could not diff the worktree: {diff.stderr.strip()[:200]}")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(diff.stdout or "(no changes)\n")
    stat = subprocess.run(["git", "-C", str(worktree), "diff", "--cached", "--shortstat", base],
                          capture_output=True, text=True).stdout.strip()
    return stat or "no changes"


def _suite_duration(test_cmd: str, workdir: Path, timeout_s: int) -> str:
    """A fragment stating how long the task's own suite took, or why it could not be timed.

    The number the caller cannot otherwise see: the timeout says what the suite may spend, and
    only a measurement says what it spends. Two repository runs read for their whole budget
    against a 121 s suite, and no line ever said "121 s".

    Measured in the working tree the run is scored in, through `bash -c` -- the same shell every
    bash action goes through (`Sandbox.wrap`) -- so a suite that only works from somewhere else
    is reported rather than quietly believed. It never raises: a preflight that kills a run is
    worse than one line saying the suite could not run.
    """
    if not test_cmd:
        return "was not timed (the task declares no test_cmd)"
    limit = max(600, int(timeout_s or 0))
    started = time.monotonic()
    try:
        done = subprocess.run(
            ["bash", "-c", test_cmd], cwd=str(workdir), capture_output=True, text=True,
            timeout=limit, env=child_env(),
        )
    except subprocess.TimeoutExpired:
        return f"could not run (it did not finish within {limit}s)"
    except OSError as exc:
        return f"could not run ({type(exc).__name__}: {exc})"
    elapsed = time.monotonic() - started
    # 126/127 are the shell's "not executable"/"not found": the command never started, so the
    # number next to it would be the cost of a failure, not of the suite. Any other exit is a
    # suite that ran and said no -- still a duration the caller needs.
    if done.returncode in (126, 127):
        return f"could not run (exit {done.returncode})"
    return f"took {elapsed:.1f}s"


def preflight_lines(task, workdir: Path, prompt_text: str,
                    args: argparse.Namespace) -> tuple[list[str], str]:
    """What the caller is about to spend, said before the model runs, plus a refusal when the
    invocation cannot be satisfied at all.

    Written after two repository runs spent their whole budget reading a brief that named ten files and
    never wrote anything (40 of 40 and 30 of 30 steps). Both times the reasonable question afterwards was
    "why did it read for forty steps", and both times the answer was a number the caller had not been
    shown -- the brief's own reading list against the budget set for it.

    Every line is a count or a comparison, never a judgement: whether a task is well-posed is not
    mechanically checkable, and a tool that pretends otherwise is worse than one that states facts.

    Returns (lines, refusal); refusal is "" when the invocation can work.
    """
    import re

    tree = Path(workdir)
    units = sorted(p for p in tree.rglob("*") if p.suffix in {".cpp", ".cc", ".cxx", ".c"} and p.is_file())
    tests = sorted(p for p in tree.rglob("*") if p.suffix in {".cpp", ".cc", ".cxx", ".py", ".js", ".ts"}
                   and p.is_file() and "test" in str(p.relative_to(tree)).lower())
    duration = _suite_duration(task.test_cmd, tree, task.test_timeout_s)
    lines = [
        f"{len(units)} translation units, {len(tests)} test sources, budget {args.steps} steps",
        f"suite `{task.test_cmd}` {duration}; it gets {task.test_timeout_s}s, a single bash action "
        f"{bash_timeout_for(task.test_timeout_s, args.timeout)}s",
    ]
    # The declared cheap check, timed the same way and shown on the same screen as the suite.
    # Measured 2026-11-02: a repository run declared its check as the delegate's own unit tests
    # (0.3 s) while the acceptance command was a different command (1.1 s); the check went red for
    # eight writes for a reason the delegate had invented, then green while the artifact regressed,
    # and the criterion was never run by anyone until the harness ran it at the limit. Both numbers
    # were one line apart the whole time and the caller had been shown only one of them.
    check_cmd = task_check_cmd(task)
    if check_cmd:
        lines.append(f"the declared check `{check_cmd}` {_suite_duration(check_cmd, tree, 120)}")
        if check_cmd.strip() != task.test_cmd.strip():
            lines.append("that is a different command from the acceptance command above: a green "
                         "check is not the acceptance criterion passing")

    # Which paths the brief names, and whether they are there to be read. A brief that names nothing
    # that exists has no entry point to start from, which is a fact worth stating out loud.
    text = prompt_text
    named = sorted(set(re.findall(r"[\w./-]*[\w-]+\.(?:cpp|cc|cxx|hpp|hh|h|py|js|ts|sh|md|txt|json|toml)",
                                  text)))
    missing = [name for name in named if not (tree / name).exists()]
    if named:
        lines.append(f"the brief names {len(named)} paths; {len(named) - len(missing)} exist in the tree"
                     + (f", missing: {', '.join(missing[:4])}" if missing else ""))
        if len(missing) == len(named):
            lines.append("WARNING: the brief names no path that exists in the tree -- there is no entry "
                         "point to start from, which is how a run spends its whole budget reading")
    else:
        lines.append("the brief names no file path at all -- no entry point to start from")

    # A repository run stages a worktree at HEAD, so anything uncommitted is invisible to it. The
    # caller writing the brief has the working tree in front of them; the model gets the commit.
    # Measured: ng-utf8-2 (45 steps) spent its last five on `git log --all` and `git fsck --lost-found`,
    # hunting history for a path its brief had named that existed only in the caller's working tree.
    # `--porcelain` excludes ignored paths by construction, which matters -- build/ output is
    # uncommitted in every project and would otherwise drown the line that is supposed to be a warning.
    repo_for_status = getattr(args, "repo", None) or getattr(task, "repo", None)
    if repo_for_status:
        dirty = _uncommitted(Path(repo_for_status).expanduser())
        if dirty:
            head = subprocess.run(["git", "-C", str(Path(repo_for_status).expanduser()),
                                   "rev-parse", "--short", "HEAD"],
                                  capture_output=True, text=True).stdout.strip()
            shown = ", ".join(dirty[:3]) + (f", +{len(dirty) - 3} more" if len(dirty) > 3 else "")
            lines.append(f"{len(dirty)} uncommitted path(s) at HEAD ({head}): {shown}")
            lines.append("WARNING: the run stages HEAD in a worktree, so none of those changes are "
                         "visible to it -- a brief naming one of them has no entry point, and a run "
                         "without an entry point spends its budget reading and hunting git history")

    return lines, ""


def _uncommitted(repo: Path) -> list[str]:
    """The paths `git status --porcelain` reports, which excludes ignored ones by construction."""
    done = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                          capture_output=True, text=True)
    if done.returncode != 0:
        return []
    return [line[3:].strip().strip('"') for line in done.stdout.splitlines() if line.strip()]


def _task_path(raw: str | None) -> Path:
    """`--task`, or the convention directory when the flag is omitted.

    A convention, not magic: the resolved path is echoed in the plan line before anything
    is spent, and a missing `.ninny` names itself instead of failing further in.
    """
    if raw:
        return Path(raw).expanduser()
    default = Path(DEFAULT_TASK_DIR)
    if not (default / "task.toml").is_file():
        raise ConfigError(
            f"no {DEFAULT_TASK_DIR}/task.toml in {Path.cwd()} "
            f"(that is the default when --task is omitted); pass --task PATH"
        )
    return default


def cmd_run(args: argparse.Namespace) -> int:
    if args.repo and args.task:
        raise ConfigError("--repo and --task are different doors: pass one of them")
    task = (
        repo_task(Path(args.repo), repo_prompt(args), args.test_cmd or "",
                  protected_globs=list(getattr(args, "protected_glob", []) or []),
                  test_globs=args.test_glob, step_limit=args.steps or 60,
                  test_timeout_s=args.test_timeout or 600,
                  check_cmd=getattr(args, "check_cmd", None))
        if args.repo
        else load_task(_task_path(args.task))
    )
    base_url, api_key, wire = resolve_endpoint(args)
    logs.register_secret(api_key)  # the process holding the key writes the log
    pricing = Pricing(base_url, api_key)
    steps = args.steps or task.step_limit

    out_root = (Path(args.out).expanduser() if args.out else Path("runs")).resolve() / task.name
    name = args.name or _default_name(args.model)
    run_dir = archive_if_exists(out_root / name, False)
    workdir = run_dir / "tree"
    base_sha = ""
    if args.repo:
        base_sha = stage_worktree(task.tree_src, workdir)
    else:
        shutil.copytree(task.tree_src, workdir, symlinks=True, dirs_exist_ok=False)

    sandbox = build_sandbox(
        args.sandbox,
        args.bwrap_path,
        share_net=False,   # the sandbox has no network; that is the point of it
        binds=task.sandbox_binds,
    )
    ok, note = sandbox.plan(workdir)
    print(f"ninny {__version__}: {note}")
    if not ok:
        print("ninny: refusing to run without a working sandbox that was asked for", file=sys.stderr)
        return 2
    if task.preflight:
        failures = [item for item in sandbox.check(task.preflight, workdir) if not item[1]]
        for command, good, output in sandbox.check(task.preflight, workdir):
            print(f"  preflight {'ok  ' if good else 'FAIL'} {command}  {output[:80]}")
        if failures:
            print(
                "ninny: a preflight command does not work inside the sandbox. Refusing to score "
                "this run: a sandbox that hides the toolchain would blame the model for it.",
                file=sys.stderr,
            )
            return 2
    if task.oracle_dir is not None:
        visible = sandbox.hides(task.oracle_dir, workdir)
        if visible is False:
            print(
                f"ninny: the oracle at {task.oracle_dir} IS readable from the working tree. The "
                "agent could write its tests from the answer key, which makes the test-first "
                "record meaningless. Use --sandbox bwrap, or pass --allow-oracle-visible to "
                "proceed and accept an unattributable result.",
                file=sys.stderr,
            )
            return 2

    environment = Environment(
        workdir,
        sandbox,
        timeout=bash_timeout_for(task.test_timeout_s, args.timeout),
        test_cmd=task.test_cmd,
        test_timeout=task.test_timeout_s,
        allow_outside=False,
    )
    if args.repo:
        lines, refusal = preflight_lines(task, workdir, repo_prompt(args), args)
        for line in lines:
            print(f"preflight: {line}")
        if refusal:
            print(f"preflight: {refusal}")
            return 2
    policy = TDDPolicy(task, workdir, require_green=True)
    client = ModelClient(
        model=args.model,
        base_url=base_url,
        api_key=api_key,
        wire=wire,
    )

    print(f"  task     {task.name}  ({task.root})")
    print(f"  model    {args.model}  via {base_url}  wire={wire}")
    print(f"  pricing  {pricing.describe(args.model)}")
    print(f"  record   order + exit codes   steps<={steps}   workdir={workdir}")
    print(f"  phases   {phases_line()}   (a test that never ran is not a red)")
    print(f"  run      {run_dir}")
    print()

    agent = Agent(
        client=client,
        environment=environment,
        policy=policy,
        task=task,
        workdir=workdir,
        run_dir=run_dir,
        pricing=pricing,
        step_limit=steps,
        wall_time_limit=0,
        sandbox_note=sandbox.plan(workdir)[1],
        log=(lambda _line: None) if args.quiet else print,
        base_sha=base_sha,
    )
    result = agent.run()
    diff_stat = (
        write_worktree_diff(workdir, base_sha, run_dir / "diff.patch")
        if args.repo
        else write_diff(task.tree_src, workdir, run_dir / "diff.patch")
    )

    print()
    print(f"=== {result.exit_status} ===")
    print(result.summary())
    print(f"  diff:       {diff_stat}")
    print(f"  trajectory: {run_dir / 'trajectory.md'}")
    print(f"  patch:      {run_dir / 'diff.patch'}")
    print(f"  log:        {_log_path()}")
    print()
    if args.repo:
        print(f"next, BY HAND: ninny check --repo {task.root} --test-cmd "
              f"{shlex.quote(args.test_cmd or '')} --tree {workdir}")
        print(f"next, BY HAND: ninny verify {run_dir}")
        print(f"next, BY HAND: ninny verdict {run_dir}")
    else:
        print(f"next, BY HAND: ninny check --task {task.root} --tree {workdir}")
    _record(
        args,
        task=task.name,
        model=args.model,
        exit_status=result.exit_status,
        steps=result.steps,
        cost_usd=result.cost,
        verdict=(result.tdd or {}).get("verdict") if isinstance(result.tdd, dict) else None,
        run_dir=run_dir,
    )
    return 0 if result.exit_status == "Submitted" else 1


# -------------------------------------------------------------------- staging
def _default_check_base(task) -> Path:
    """Where `check` and `verify-task` stage trees when no --out is given.

    NOT inside the task directory. Staging there copied the task, built it, and left the
    build output behind: verifying all eight tasks repeatedly grew the repository past
    1 GB, and every `verify-task` added tens of megabytes of gitignored debris to a tree
    that is meant to be source. A check is disposable, so its scratch lives in the OS
    temp dir; pass --out when the artifacts are wanted somewhere specific.
    """
    return Path(tempfile.gettempdir()) / "ninny-checks" / task.name


def _stage(task, tree: Path, base: Path, label: str = "") -> Path:
    """A submission and the oracle, side by side, outside the submission.

    Absolute paths throughout: NINNY_TREE is handed to the oracle, which runs with
    cwd inside the staging directory, so a relative path would resolve against the
    wrong place and the oracle would grade a directory that is not there. That bug
    produced a confident pass that meant nothing, which is why it is spelled out.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S") + (f"-{label}" if label else "")
    work = (base / stamp).resolve()
    index = 1
    while work.exists():  # two checks in the same second must not collide
        work = (base / f"{stamp}-{index}").resolve()
        index += 1
    work.mkdir(parents=True, exist_ok=True)
    shutil.copytree(tree, work / "tree", symlinks=True)
    if task.oracle_dir is not None:
        shutil.copytree(task.oracle_dir, work / "oracle", symlinks=True)
    return work


def _live_oracle_log(tree: Path, work: Path, output: str) -> Path:
    """Write the oracle's output beside the tree it graded, and say where it went.

    The staging directory is where the oracle RUNS, and it lives under TMPDIR -- which on some
    machines is a scratch directory that prunes idle entries. A log left there is evidence with
    a half-life, and "every run leaves an oracle log" is a claim this repository makes in two
    places. So when the tree sits inside a run directory (its parent holds a result.json, the
    thing that makes a directory a run) the log is written there, where the rest of the record
    is; anywhere else the staging path stands, and an unwritable destination falls back to it
    rather than losing the output.
    """
    if (tree.parent / "result.json").is_file():
        durable = tree.parent / "oracle.log"
        try:
            durable.write_text(output)
            return durable
        except OSError:
            pass
    return work / "oracle.log"


def _run_oracle(task, work: Path, timeout: float | None = None,
                sandbox=None) -> tuple[int, str]:
    """Run the oracle in a staged directory. `timeout` raises `subprocess.TimeoutExpired`.

    `check` and `verify-task` run uncapped, as they always have; `ninny verify` passes its
    `--timeout`, because there the command is replaying model-authored code and a hang must end.

    With a `sandbox` (a `ninny.sandbox.Sandbox`), the oracle runs through `sandbox.run`, which owns
    the child environment -- so NINNY_TREE and NINNY_ORACLE are exported in the command string
    itself. Exported, not prefixed: `NINNY_TREE=x cmd "$NINNY_TREE"` expands the argument before
    the assignment takes effect, and a prefix reaches only the first command of a list.
    """
    if sandbox is not None:
        command = (f"export NINNY_TREE={shlex.quote(str(work / 'tree'))} "
                   f"NINNY_ORACLE={shlex.quote(str(work / 'oracle'))}\n{task.oracle_cmd}")
        completed = sandbox.run(command, work, timeout)
        output = (completed.stdout or "") + (completed.stderr or "")
        (work / "oracle.log").write_text(output)
        return completed.returncode, output
    env = dict(os.environ)
    env["NINNY_TREE"] = str(work / "tree")
    env["NINNY_ORACLE"] = str(work / "oracle")
    completed = subprocess.run(task.oracle_cmd, shell=True, cwd=str(work), env=env,
                               capture_output=True, text=True, timeout=timeout)
    output = (completed.stdout or "") + (completed.stderr or "")
    (work / "oracle.log").write_text(output)
    return completed.returncode, output


# Exit codes that mean "the oracle ran and said no", and codes that mean "it never ran".
# 2 is the contract's "could not run"; 126/127 are the shell's "not executable"/"not found".
# Anything else non-zero is a program that ran and failed. The distinction matters because
# "the oracle is RED on the starting tree" is a CONTROL: a 127 (a typo'd script name, a
# missing interpreter) would otherwise count as proof that the oracle rejects a stub, when
# in fact it never executed a line.
_NEVER_RAN_CODES = {2, 126, 127}


def _oracle_said_no(code: int) -> bool:
    """True when the oracle ran and rejected the tree -- a real RED."""
    return code != 0 and code not in _NEVER_RAN_CODES


def _oracle_exit_note(code: int) -> str:
    """The parenthetical that goes next to a control's verdict."""
    if code in _NEVER_RAN_CODES:
        return f"exit {code} -- the oracle did not run at all, so this proves nothing"
    return f"exit {code}"


def _run_own_suite(task, work: Path) -> tuple[int, str]:
    """The task's own test command, in a staged tree, with no sandbox.

    This is about the task, not about a model: a tree whose own suite already fails
    sends the agent chasing pre-existing failures instead of the actual work.
    """
    try:
        completed = subprocess.run(task.test_cmd, shell=True, cwd=str(work / "tree"),
                                   capture_output=True, text=True,
                                   timeout=max(600, task.test_timeout_s))
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {max(600, task.test_timeout_s)}s\n"
    return completed.returncode, (completed.stdout or "") + (completed.stderr or "")


# ---------------------------------------------------------------------- check
def _check_repo(args: argparse.Namespace, tree: Path) -> int:
    """`check` on the repository door: run the declared command in the tree and report the contract.

    A task's `check` runs an ORACLE -- a program that already knows what correct means, staged beside
    the tree with the fixture hidden. A repository has none, so what can be checked is the one thing the
    run was graded on: whether the acceptance command still says what it said. It is worth having,
    because in repository mode `verdict` grades only the handback, and until this existed the acceptance
    evidence was whatever the harness had recorded about itself.

    Same contract as everywhere else: 0 ran and passed, 1 ran and failed, and 2/126/127 (never started)
    or 124 (cut off) are "nothing was observed" -- never a failing test.
    """
    if not args.test_cmd:
        print("ninny: check --repo needs --test-cmd, the command the run was graded on",
              file=sys.stderr)
        return 2
    print(f"ninny check --repo: {args.test_cmd}   (cwd={tree})")
    code, seconds = run_one(args.test_cmd, tree, max(600, int(args.test_timeout or 600)))
    print()
    if code == 0:
        print(f"GATE PASSED -- the acceptance command ran and passed ({seconds}s)")
        return 0
    if code == 1:
        print(f"GATE FAILED -- the acceptance command ran and failed ({seconds}s)")
        return 1
    why = {124: "was cut off", 126: "never started", 127: "was not found"}.get(code, "never ran")
    print(f"NOTHING OBSERVED -- exit {code}: the acceptance command {why} ({seconds}s)")
    return 2


def cmd_check(args: argparse.Namespace) -> int:
    tree = Path(args.tree).expanduser().resolve()
    if not tree.is_dir():
        print(f"ninny: {tree} is not a directory", file=sys.stderr)
        return 2
    if getattr(args, "repo", None):
        return _check_repo(args, tree)
    task = load_task(_task_path(args.task))
    if not task.oracle_cmd:
        print(f"ninny: task {task.name} declares no oracle_cmd", file=sys.stderr)
        return 2

    base = Path(args.out).expanduser() if args.out else _default_check_base(task)
    work = _stage(task, tree, base)
    print(f"ninny check: {task.oracle_cmd}   (cwd={work}, NINNY_TREE={work / 'tree'})")
    code, output = _run_oracle(task, work)
    print(output.rstrip())
    print(f"\nexit {code}   log: {_live_oracle_log(tree, work, output)}")
    _record(args, task=task.name, verdict=_last_line(output))
    return code


# ---------------------------------------------------------------- verdict


def cmd_verdict(args: argparse.Namespace) -> int:
    """Say whether a run's handback is evidence, in one line, and exit with the answer.

    The exit code is the API: 0 artifact present AND independently verified by a current
    `verify.json`, 1 handed back unproven (`reasons` says how -- including "never verified" and
    "verification is stale"), 2 nothing was handed back. A caller applies the patch on 0 and can
    say why; a caller that refuses on 1 routes on `reasons`; a caller that sees 2 knows no
    delegate opinion is being graded at all.
    """
    where = Path(args.run).expanduser()
    run_dir = where if where.is_dir() else where.parent
    record = where / "result.json" if where.is_dir() else where
    if not record.is_file():
        print(json.dumps({"verdict": "no-handback", "exit": verdict.EXIT_NO_HANDBACK,
                          "run": str(where), "reasons": [f"no result.json at {where}"],
                          "verified": False, "verification": None},
                         sort_keys=True))
        return verdict.EXIT_NO_HANDBACK
    try:
        result = json.loads(record.read_text())
    except (OSError, json.JSONDecodeError) as error:
        print(json.dumps({"verdict": "no-handback", "exit": verdict.EXIT_NO_HANDBACK,
                          "run": str(run_dir), "reasons": [f"unreadable record: {error}"],
                          "verified": False, "verification": None},
                         sort_keys=True))
        return verdict.EXIT_NO_HANDBACK
    code, line = verdict.verdict_of(result)

    # The files are read here so `with_verification` stays a pure function of what it is handed.
    patch = run_dir / "diff.patch"
    patch_sha256 = hashlib.sha256(patch.read_bytes()).hexdigest() if patch.is_file() else ""
    verify_json = run_dir / "verify.json"
    verification = None
    if verify_json.is_file():
        try:
            verification = json.loads(verify_json.read_text())
        except (OSError, json.JSONDecodeError) as error:
            verification = {"verified": False, "reasons": [f"unreadable verify.json: {error}"]}
        if not isinstance(verification, dict):
            verification = {"verified": False,
                            "reasons": ["unreadable verify.json: not a JSON object"]}
    code, line = verdict.with_verification(code, line, verification, patch_sha256)

    line["run"] = str(run_dir)
    line["patch"] = str(patch) if patch.is_file() else None
    line["verification"] = str(verify_json) if verify_json.is_file() else None
    print(json.dumps(line, sort_keys=True))
    return code


# --------------------------------------------------------------------- verify
def cmd_verify_run(args: argparse.Namespace) -> int:
    """Rebuild a run's handback from its starting point and run the acceptance command on it.

    Not `verify-task`: that one proves a TASK grades correctly; this one replays a RUN. The exit
    code is the API -- 0 verified, 1 verification ran and failed, 2 it could not be run -- and the
    last line is JSON for a caller that routes on it. The acceptance command runs inside bubblewrap
    when one is found (`--sandbox auto`, the default) and on the host with `--sandbox none`, which
    `ninny.verify` says out loud on stderr before it starts one.
    """
    from .verify import EXIT_FAILED, EXIT_VERIFIED, verify_run

    run_dir = Path(args.run).expanduser()
    out = Path(args.out).expanduser() if args.out else None
    result = verify_run(run_dir, timeout=args.timeout, out=out,
                        sandbox=args.sandbox, bwrap_path=args.bwrap_path, bind=args.bind)
    for line in result.stages:
        print(line)
    if result.exit_code == EXIT_VERIFIED:
        print(f"verified: patch applies, tree hash matches, acceptance exit {result.command_exit}")
    elif result.exit_code == EXIT_FAILED:
        print(f"not verified: {'; '.join(result.reasons)}")
    else:
        print(f"cannot verify: {'; '.join(result.reasons)}")
    print(json.dumps({"verified": result.verified, "exit": result.exit_code,
                      "rebuilt_tree_sha256": result.rebuilt_tree_sha256,
                      "reasons": result.reasons}))
    _record(args, verdict={EXIT_VERIFIED: "verified", EXIT_FAILED: "not-verified"}.get(
        result.exit_code, "cannot-verify"), run_dir=run_dir.resolve())
    return result.exit_code


# --------------------------------------------------------------- verify-patch
def cmd_verify_patch(args: argparse.Namespace) -> int:
    """Apply a patch Ninny did not produce to a named base, and run the repository's gate on it.

    The other door into `verify`: no run record, no model, just a repository, a commit, a patch file
    and a command. Same contract -- 0 verified, 1 ran and failed, 2 could not run -- with one line per
    stage and a JSON object as the last line of stdout. Without `--expect-tree`, verified means
    "applies to the base and the command exits 0", and nothing about any handback.
    """
    from .verify_patch import EXIT_FAILED, EXIT_VERIFIED, verify_patch

    result = verify_patch(
        args.repo, args.base, args.patch, args.test_cmd, expect_tree=args.expect_tree,
        timeout=args.timeout, out=Path(args.out).expanduser() if args.out else None,
        sandbox=args.sandbox, bwrap_path=args.bwrap_path, bind=args.bind,
        record_dir=Path(args.record).expanduser() if args.record else None)
    for line in result.stages:
        print(line)
    if result.exit_code == EXIT_VERIFIED:
        what = "tree matches --expect-tree, " if result.expected_tree_sha256 else ""
        print(f"verified: patch applies to the base, {what}acceptance exit {result.command_exit}")
    elif result.exit_code == EXIT_FAILED:
        print(f"not verified: {'; '.join(result.reasons)}")
    else:
        print(f"cannot verify: {'; '.join(result.reasons)}")
    if result.record:
        print(f"record: {result.record}")
    print(json.dumps({"kind": "patch", "verified": result.verified, "exit": result.exit_code,
                      "repo": result.repo, "base_sha": result.base_sha,
                      "patch_sha256": result.patch_sha256, "tree_sha256": result.tree_sha256,
                      "command": result.command, "command_exit": result.command_exit,
                      "sandbox": result.sandbox, "binds": result.binds,
                      "reasons": result.reasons}))
    _record(args, verdict={EXIT_VERIFIED: "verified", EXIT_FAILED: "not-verified"}.get(
        result.exit_code, "cannot-verify"))
    return result.exit_code


# ---------------------------------------------------------------- verify-task
def cmd_verify(args: argparse.Namespace) -> int:
    """Prove a task grades the way it must, before any money is spent on it.

    Both directions, because either one alone is a trap. An oracle that never fails
    cannot tell you a submission is right -- it would say the task was solved by the
    stub. An oracle that never passes cannot tell you the task is solvable at all.
    A task that has not passed both is untrusted, and says so.
    """
    task = load_task(_task_path(args.task))
    base = Path(args.out).expanduser() if args.out else _default_check_base(task)

    fixed: Path | None = None
    if args.fixed:
        fixed = Path(args.fixed).expanduser().resolve()
    elif task.meta.get("fixed_tree"):
        fixed = (task.root / str(task.meta["fixed_tree"])).resolve()

    print(f"ninny verify-task: {task.name}  ({task.root})")
    checks: list[tuple[str, str, str]] = []

    given = _stage(task, task.tree_src, base, "given")

    code, output = _run_own_suite(task, given)
    (given / "own-tests.log").write_text(output)
    # Informational, never fatal. A runner that fails on an empty suite is a good
    # runner -- that is what stops a vacuous suite from counting as a pass -- so a
    # red start is expected for a task whose suite begins empty, and the keeper is
    # the one who knows which case this is.
    if code == 0:
        checks.append(("INFO", "the tree the agent starts from is already green under its own test command", f"exit {code}"))
    else:
        checks.append((
            "INFO",
            "own test command fails on the tree the agent starts from",
            f"exit {code} -- expected when the suite starts empty and the runner fails on an "
            "empty suite; otherwise the agent will chase failures it did not cause",
        ))

    if not task.oracle_cmd:
        checks.append(("FAIL", "the task declares an oracle_cmd", "no oracle_cmd in task.toml"))
    else:
        code, _ = _run_oracle(task, given)
        if _oracle_said_no(code):
            checks.append(("PASS", "oracle is RED on the given tree", _oracle_exit_note(code)))
        elif code != 0:
            # The oracle never ran. That is a broken oracle, not a passing control, and the
            # difference decides whether the task gets a model's money spent on it.
            checks.append(("FAIL", "oracle is RED on the given tree", _oracle_exit_note(code)))
        else:
            checks.append(
                ("FAIL", "oracle is RED on the given tree",
                 "exit 0 -- it passes on the tree the agent starts from, so it grades nothing")
            )

    if not task.oracle_cmd or fixed is None or not fixed.is_dir():
        detail = ("no oracle_cmd" if not task.oracle_cmd else
                  "no fixed tree: pass --fixed PATH, or set fixed_tree in task.toml")
        checks.append(("SKIP", "oracle is GREEN on the fixed tree", detail))
    else:
        good = _stage(task, fixed, base, "fixed")
        code, _ = _run_oracle(task, good)
        if code == 0:
            checks.append(("PASS", "oracle is GREEN on the fixed tree", _oracle_exit_note(code)))
        elif not _oracle_said_no(code):
            checks.append(("FAIL", "oracle is GREEN on the fixed tree", _oracle_exit_note(code)))
        else:
            checks.append(
                ("FAIL", "oracle is GREEN on the fixed tree",
                 f"exit {code} -- it does not pass on the known-good tree, so the task may be unsolvable")
            )

    # The third control: the task's own runner must report a planted failing test as a red.
    #
    # Both controls above grade the ORACLE, and neither ever runs test_cmd against a case it
    # can see failing -- which is how `tasks/intset` shipped a genuine red reported as exit 2
    # ("nothing ran") and `tasks/bits` shipped refusing the edit it required, while both
    # passed every control here for weeks.
    #
    # The dataset has to be a PLANTED test, not a broken answer key: the answer key carries no
    # suite (the agent writes that), so `test_cmd` on it correctly answers 2 -- "nothing ran" --
    # and asks the runner nothing. Measured on all four tasks that were tried that way.
    control_red = "own test command reports a planted failing test as a red"
    recipe = str(task.meta.get("probe_cmd") or "").strip()
    if not recipe:
        checks.append(("INFO", control_red,
                       "no probe_cmd in task.toml, so this control did not run"))
    else:
        # A separate staged copy of the tree the agent starts from: the probe must never
        # touch the task on disk.
        probed = _stage(task, task.tree_src, base, "probe")
        try:
            done = subprocess.run(recipe, shell=True, cwd=str(probed), capture_output=True,
                                  text=True, timeout=max(600, task.test_timeout_s))
        except subprocess.TimeoutExpired:
            checks.append(("FAIL", control_red,
                           f"the probe recipe timed out after {max(600, task.test_timeout_s)}s"))
        else:
            if done.returncode != 0:
                # A recipe that did not land plants nothing, and the suite is then green for a
                # reason that has nothing to do with the runner: say which it was.
                checks.append(("FAIL", control_red,
                               f"the probe recipe exited {done.returncode} -- it did not land, "
                               "so no failing test was planted"))
            else:
                code, output = _run_own_suite(task, probed)
                (probed / "own-tests.log").write_text(output)
                if code == 1:
                    checks.append(("PASS", control_red,
                                   "exit 1 -- it ran, and failed, which is what a red is"))
                elif code == 0:
                    checks.append(("FAIL", control_red,
                                   "exit 0 -- the suite passed with a failing test planted, so "
                                   "it cannot see a red"))
                elif code in (126, 127):
                    checks.append(("FAIL", control_red,
                                   f"exit {code} -- the test command could not be run at all in "
                                   "the probed tree"))
                else:
                    checks.append(("FAIL", control_red,
                                   f"exit {code} -- nothing ran for a planted failing test: the "
                                   "runner misreports a red as a build error"))

    print()
    for verdict, name, detail in checks:
        print(f"  {verdict:4}  {name}   ({detail})")
    print()

    failed = [c for c in checks if c[0] == "FAIL"]
    if failed:
        _record(args, task=task.name, verdict="BROKEN TASK")
        print(f"BROKEN TASK: {failed[0][1]}")
        return 1
    if any(c[0] == "SKIP" for c in checks):
        _record(args, task=task.name, verdict="UNVERIFIED")
        print("UNVERIFIED: not every control has been run, so this task is not trusted yet.")
        return 2
    _record(args, task=task.name, verdict="VERIFIED")
    # Say how much was actually proven. A task with no sabotage recipe is not a task with a
    # runner that lies -- it is a task whose runner nobody has asked yet.
    ran = [c for c in checks if c[0] == "PASS"]
    absent = [c for c in checks if c[0] == "INFO" and "did not run" in c[2]]
    note = f"{len(ran)} controls ran"
    if absent:
        note += f"; {len(absent)} did not: {absent[0][1]} ({absent[0][2]})"
    print(f"VERIFIED: the oracle fails where it must, and passes where it must.  ({note})")
    return 0


# ---------------------------------------------------------------------- runner
def cmd_runner(args: argparse.Namespace) -> int:
    """A task's adapter, from its config: print it, write it, or check the one on disk.

    The adapter is the only part of Ninny that has to know a language: it turns a toolchain's
    output into the 0/1/2 contract. Six of them were hand-written, 41-72 lines each, and every
    defect of the 2026-10-23 campaign lived in that layer -- so it became a nine-key config
    (`ninny/runner.py`) rendered into the tree. Rendered, not interpreted: the file stays real,
    the agent still reads it, the gate checks it against its config, and `test_cmd` is unchanged.
    """
    from .runner import config_for, drift, render, rendered_path

    task = load_task(_task_path(args.task))
    config = config_for(task.meta)
    if config is None:
        print(f"ninny runner: {task.name} declares no [runner] table -- it brings its own adapter")
        return 0
    if args.check:
        ok, note = drift(task.root, task.meta)
        print(f"  {'ok  ' if ok else 'FAIL'}  {task.name}: {note}")
        _record(args, task=task.name, verdict="RUNNER-OK" if ok else "RUNNER-DRIFT")
        return 0 if ok else 1
    script = render(config)
    if args.write:
        from .runner import rendered_paths

        for target in rendered_paths(task.root, task.meta):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(script)
            target.chmod(0o755)
            print(f"wrote {target}  ({len(script.splitlines())} lines, rendered from [runner])")
        return 0
    print(script, end="")
    return 0


# --------------------------------------------------------------------- doctor
def _task_tools(task_root: Path) -> list[str]:
    """The executables a task actually asks for: its preflight, and its adapter's own commands.

    Doctor used to name a fixed list of C++ tools, which is the one place the harness knew a
    language. A task declares what it needs; this reads that instead.
    """
    task = load_task(task_root)
    tools: list[str] = []
    for entry in task.meta.get("preflight", []) or []:
        tools.append(str(entry).split()[0])
    table = task.meta.get("runner") or {}
    for key in ("build", "run"):
        command = str(table.get(key) or "").strip()
        if not command:
            continue
        first = command.split(";")[0].split("&&")[0].strip().split()[0]
        # A leading VAR=value is a shell assignment, and ./x is the task's own built artefact:
        # neither is a tool this machine must have before the task can run.
        if "=" in first or first.startswith((".", "/", "$")):
            continue
        tools.append(first)
    return [tool for tool in dict.fromkeys(tools) if tool]


def cmd_doctor(args: argparse.Namespace) -> int:
    print(f"ninny {__version__}  (a fork of {UPSTREAM} -- {UPSTREAM_URL})")
    print(f"python {sys.version.split()[0]} at {sys.executable}")
    third_party = _third_party_imports()
    print(f"third-party imports in ninny/: {third_party or 'none (standard library only)'}")
    bwrap = find_bwrap(args.bwrap_path)
    print(f"bubblewrap: {bwrap or 'not found (sandbox none is the only option)'}")
    if bwrap:
        probe = Path(args.out or ".").expanduser().resolve()
        sandbox = build_sandbox("bwrap", bwrap)
        ok, note = sandbox.plan(probe)
        print(f"  probe: {'ok' if ok else 'FAILED'} -- {note}")
    base_url, api_key, _ = resolve_endpoint(args)
    print(f"endpoint: {base_url}")
    pricing = Pricing(base_url, api_key, fetch=True)
    catalog = pricing._catalog_models()
    print(f"  catalogue: {len(catalog)} models" if catalog else "  catalogue: unavailable")
    for tool in ("python3", "git"):
        print(f"  tool {tool}: {shutil.which(tool) or 'MISSING'}")
    roots: list[Path] = []
    if getattr(args, "task", None):
        roots = [_task_path(args.task)]
    elif Path("tasks").is_dir():
        roots = sorted(p for p in Path("tasks").iterdir() if p.is_dir())
    for root in roots:
        try:
            tools = _task_tools(root)
        except Exception as exc:  # a task this machine cannot even read is worth saying
            print(f"  task {root.name}: unreadable ({exc})")
            continue
        state = ", ".join(f"{tool} {'ok' if shutil.which(tool) else 'MISSING'}" for tool in tools)
        print(f"  task {root.name} needs: {state or 'nothing declared'}")
    return 0


# -------------------------------------------------------------------- helpers
def resolve_endpoint(args) -> tuple[str, str, str]:
    if getattr(args, "base_url", None):
        base_url = args.base_url
        wire = getattr(args, "wire", "chat")
        key = getattr(args, "api_key", "") or os.environ.get("NINNY_API_KEY", "")
        return base_url.rstrip("/"), key, wire
    provider = getattr(args, "provider", None) or os.environ.get("NINNY_PROVIDER") or "local"
    if provider not in PROVIDERS:
        raise ModelError(
            f"unknown provider {provider!r}. Known: {', '.join(sorted(PROVIDERS))}. "
            "For anything else pass --base-url."
        )
    preset = PROVIDERS[provider]
    key = getattr(args, "api_key", "") or os.environ.get(preset["key_env"], "")
    wire = getattr(args, "wire", None) or preset["wire"]
    return preset["base_url"].rstrip("/"), key, wire


def _default_name(model: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", model.lower()).strip("-").split("-")[-1] or "run"
    return slug


def archive_if_exists(run_dir: Path, force: bool) -> Path:
    if not run_dir.exists():
        return run_dir
    if not force:
        raise ConfigError(f"{run_dir} already exists; pick another --name (nothing is deleted)")
    index = 1
    while (run_dir.parent / f"{run_dir.name}.rep{index}").exists():
        index += 1
    target = run_dir.parent / f"{run_dir.name}.rep{index}"
    run_dir.rename(target)
    print(f"archived previous run -> {target}")
    return run_dir


def _third_party_imports() -> list[str]:
    import ast

    package = Path(__file__).parent
    stdlib = set(sys.stdlib_module_names)
    found: set[str] = set()
    for path in package.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:  # a relative import: `from .runner import ...` is ours
                    continue
                names = [(node.module or "").split(".")[0]]
            else:
                continue
            for name in names:
                if name and name != "ninny" and name not in stdlib:
                    found.add(name)
    return sorted(found)


def _log_path() -> str:
    """Where this invocation's transcript is going, for the reader who has to find it."""
    session_log = logs.current()
    return str(session_log.path) if session_log is not None and session_log.path else "(no log)"


def _last_line(text: str) -> str:
    """The oracle's own last word -- its verdict, not a summary of ours."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:80] if lines else ""


def _log_name(args) -> str:
    """What to call this invocation in the log file name."""
    named = getattr(args, "name", None) or getattr(args, "task", None) or ""
    return Path(named).expanduser().name if named else ""


def _record(args, **fields: object) -> None:
    """Hand facts to `main`, which writes the one history line for this invocation.

    The write lives in one place on purpose. A run that dies in the middle still gets its
    line, because the line is written by the code that did not die -- otherwise the index
    would be a list of the runs that succeeded, which is exactly backwards.
    """
    current = dict(getattr(args, "_record", None) or {})
    current.update({key: value for key, value in fields.items() if value is not None})
    args._record = current


# -------------------------------------------------------------------- argparse
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ninny", description="a tiny coding-agent harness")
    parser.add_argument("--version", action="version", version=f"ninny {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="one model, one task")
    run.add_argument("--task", help="task directory (contains task.toml); default ./.ninny")
    run.add_argument("--repo", help="work on a git repository directly: a worktree at HEAD, no "
                                    "fixture, no oracle. Needs --prompt (or --prompt-file) and "
                                    "--test-cmd; see --test-glob for test/source labels")
    run.add_argument("--prompt", help="what to do, for --repo: the task text")
    run.add_argument("--prompt-file", help="what to do, for --repo: a file to read it from")
    run.add_argument("--test-cmd", help="how the change is exercised, for --repo. Required, and "
                                       "never guessed: repos differ, and a wrong guess is worse")
    run.add_argument("--test-glob", action="append",
                     help="a path pattern that is a test file, for --repo (repeatable). It only "
                          "classifies writes for the record; nothing is refused without it, but "
                          "no write can be labelled a test or a source write")
    run.add_argument("--protected-glob", action="append", default=[],
                     help="a path pattern the file tools may NOT write, for --repo (repeatable). "
                          "Declared, never defaulted: name the acceptance command's own files "
                          "(e.g. --protected-glob 'tools/**') so a run cannot edit what grades it")
    run.add_argument("--model", required=True, help="model id as the endpoint spells it")
    run.add_argument("--provider", help=f"one of {', '.join(sorted(PROVIDERS))}")
    run.add_argument("--wire", choices=["chat", "completions"], default="chat",
                     help="protocol shape, for an endpoint that is not OpenAI-shaped")
    run.add_argument("--base-url", help="any OpenAI-compatible endpoint; overrides --provider")
    run.add_argument("--sandbox", choices=["none", "bwrap"], default="none")
    run.add_argument("--bwrap-path", help="path to a bwrap binary, if it is not on PATH")
    run.add_argument("--steps", type=int, help="step limit (default: the task's)")
    run.add_argument("--timeout", type=int, help="per bash action, seconds")
    run.add_argument("--check-cmd", help="a cheap check --repo runs at the step limit, e.g. a build; "
                                         "a task declares its own as [runner] build")
    run.add_argument("--test-timeout", type=int,
                     help="seconds for --repo's own suite (default 600); a task declares its own in "
                          "task.toml")
    run.add_argument("--out", help="output root (default: ./runs)")
    run.add_argument("--name", help="arm name (default: the model slug)")
    run.add_argument("--quiet", action="store_true")
    run.set_defaults(func=cmd_run)

    check = sub.add_parser("check", help="run the task's oracle on a submission, outside the tree")
    check.add_argument("--task", help="task directory (contains task.toml); default ./.ninny")
    check.add_argument("--repo", help="a repository run's door: no oracle, just the command it was "
                                      "graded on (needs --test-cmd)")
    check.add_argument("--test-cmd", help="with --repo: the acceptance command to re-run in the tree")
    check.add_argument("--test-timeout", type=int, help="with --repo: seconds for that command (600)")
    check.add_argument("--tree", required=True, help="the submission to judge")
    check.add_argument("--out", help="where to stage the check (default: $TMPDIR/ninny-checks/<task>)")
    check.set_defaults(func=cmd_check)

    verdict_parser = sub.add_parser(
        "verdict", help="say whether a run's handback is evidence, in one line")
    verdict_parser.add_argument("run", help="a run directory, or the path to its result.json")
    verdict_parser.set_defaults(func=cmd_verdict)

    verify_run_parser = sub.add_parser(
        "verify",
        help="rebuild a run's handback from its starting tree and run the acceptance command "
             "(inside bubblewrap when available): 0 verified, 1 failed, 2 cannot verify")
    verify_run_parser.add_argument("run", help="a run directory: trajectory.json, diff.patch, tree/")
    verify_run_parser.add_argument("--timeout", type=int, default=600,
                                   help="seconds for the acceptance command (default 600)")
    verify_run_parser.add_argument("--out", help="scratch root, outside the run directory "
                                                 "(default: $TMPDIR/ninny-verify/<run-name>)")
    verify_run_parser.add_argument(
        "--sandbox", choices=["auto", "none", "bwrap"], default="auto",
        help="where the acceptance command runs: auto (default) is bwrap when a binary is found, "
             "otherwise none; none runs it on the host as you and prints NO SANDBOX")
    verify_run_parser.add_argument("--bwrap-path", help="path to a bwrap binary, if it is not on PATH")
    verify_run_parser.add_argument("--bind", action="append", metavar="PATH",
                                   help="extra path to bind read-only into bwrap (repeatable); use "
                                        "for a toolchain installed under $HOME")
    verify_run_parser.set_defaults(func=cmd_verify_run)

    patch_parser = sub.add_parser(
        "verify-patch",
        help="apply a patch Ninny did not produce to a base commit and run the acceptance command "
             "(inside bubblewrap when available): 0 verified, 1 failed, 2 cannot verify")
    patch_parser.add_argument("--repo", required=True, help="the git repository the patch is for")
    patch_parser.add_argument("--base", required=True,
                              help="the commit the patch was written against (must still exist)")
    patch_parser.add_argument("--patch", required=True,
                              help="a unified diff against --base (`git diff` or `diff -u`, -p1)")
    patch_parser.add_argument("--test-cmd", required=True,
                              help="the acceptance command, run in the rebuilt worktree")
    patch_parser.add_argument("--expect-tree",
                              help="a tree_digest the rebuilt tree must equal; without it, "
                                   "verified means only: applies to base and the command exits 0")
    patch_parser.add_argument("--timeout", type=int, default=600,
                              help="seconds for the acceptance command (default 600)")
    patch_parser.add_argument("--out", help="scratch root, outside the repository and the patch's "
                                            "directory (default: $TMPDIR/ninny-verify-patch/<stem>)")
    patch_parser.add_argument("--record", help="directory for <patch>.verify.json and "
                                               "<patch>.verify.log (default: beside the patch)")
    patch_parser.add_argument(
        "--sandbox", choices=["auto", "none", "bwrap"], default="auto",
        help="where the acceptance command runs: auto (default) is bwrap when a binary is found, "
             "otherwise none; none runs it on the host as you and prints NO SANDBOX")
    patch_parser.add_argument("--bwrap-path", help="path to a bwrap binary, if it is not on PATH")
    patch_parser.add_argument("--bind", action="append", metavar="PATH",
                              help="extra path to bind read-only into bwrap (repeatable); use for "
                                   "a toolchain installed under $HOME")
    patch_parser.set_defaults(func=cmd_verify_patch)

    verify = sub.add_parser(
        "verify-task",
        help="prove a task's oracle fails where it must and passes where it must",
    )
    verify.add_argument("--task", help="task directory (contains task.toml); default ./.ninny")
    verify.add_argument("--fixed", help="a tree the task is known to be solvable on (the GREEN control)")
    verify.add_argument("--out", help="where to stage the checks (default: $TMPDIR/ninny-checks/<task>)")
    verify.set_defaults(func=cmd_verify)

    runner = sub.add_parser("runner", help="a task's adapter, rendered from its [runner] config")
    runner.add_argument("--task", help="task directory (contains task.toml); default ./.ninny")
    runner.add_argument("--write", action="store_true",
                        help="write the rendered adapter into the tree")
    runner.add_argument("--check", action="store_true",
                        help="fail when the adapter on disk differs from the config")
    runner.set_defaults(func=cmd_runner)

    doctor = sub.add_parser("doctor", help="what this machine can do")
    doctor.add_argument("--task", help="report the tools one task needs; default: every task here")
    doctor.add_argument("--provider")
    doctor.add_argument("--base-url")
    doctor.add_argument("--bwrap-path")
    doctor.add_argument("--out")
    doctor.set_defaults(func=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    """One invocation: a transcript, and one line in the index.

    The log wraps the whole command, the failure paths included, so a run that dies still
    leaves both. Otherwise "what has Ninny been doing?" would be answerable only for the
    runs that went right, which is exactly backwards.
    """
    args = build_parser().parse_args(argv)
    with logs.session(args.command, _log_name(args), enabled=True) as session_log:
        try:
            code = args.func(args)
        except (ConfigError, SandboxError, ModelError) as exc:
            print(f"ninny: {exc}", file=sys.stderr)
            code = 2
        except KeyboardInterrupt:
            print("ninny: interrupted", file=sys.stderr)
            code = 130
    # Always. A record you can switch off is not a record, and the whole point of the index is
    # that "what has Ninny been doing?" is answerable for the runs that went wrong too.
    fields = dict(getattr(args, "_record", None) or {})
    fields.setdefault("exit_status", code)
    fields["log_file"] = session_log.path
    logs.record(args.command, **fields)
    return code
