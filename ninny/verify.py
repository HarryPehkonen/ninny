"""`ninny verify <run>`: rebuild a handback from its starting point, and run the acceptance command on it.

A verdict reads the run's own record. It can say the right things happened -- a red, a green after the
last write -- and still not prove that `diff.patch` turns the starting tree into the tree that came back,
or that the acceptance command passes on that tree. Both are mechanical questions, so this answers them
mechanically: copy the pristine starting tree (a task's `tree/`, or a repository's commit), apply the
patch, compare the rebuilt tree's digest with the one recorded at handback, and only then run the
acceptance command there. Nothing here reads the run's own `tree/`, because that is the thing in question.

The exit code is the API, as everywhere else: 0 verified, 1 verification ran and failed, 2 it could not
be run at all. A 2 is never a failing patch -- a missing record or a vanished base commit says nothing
about the work.

SECURITY: a model-authored patch is untrusted code, and the acceptance command executes it. By default
(`sandbox="auto"`) that command runs inside bubblewrap when a bwrap binary is found: the same wrapper
`ninny run` uses, with no network, `/usr` and `/etc` read-only, the staged tree read-write, and only the
task's declared binds (or, for a repository run, the repository read-only) beside them. That limits
what the command can see and write; it does not make the patch safe, and it hides nothing from the
kernel. With `sandbox="none"` -- chosen, or the fallback when no bwrap is found -- the command runs ON
THE HOST, as the invoking user, and a `NO SANDBOX` warning goes to stderr every time. `verify.json`
records which one ran. Either way, `verified` means "the patch rebuilds the handback and the acceptance
command passed on it", never "this patch was safe to run".
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from ninny.artifacts import tree_digest
from ninny.cli import _run_oracle, _stage
from ninny.config import ConfigError, load_task
from ninny.sandbox import SandboxError, build_sandbox, find_bwrap

EXIT_VERIFIED = 0
EXIT_FAILED = 1
EXIT_CANNOT = 2

# What `write_diff` and `write_worktree_diff` put in `diff.patch` when the run changed nothing. It is
# not a patch, so neither `git apply` nor `patch` accepts it, and a run that handed back the starting
# tree untouched would otherwise read as "patch does not apply" -- a failure the run did not commit.
NO_CHANGES = "(no changes)\n"

NO_SANDBOX_WARNING = (
    "ninny verify: NO SANDBOX -- the acceptance command runs a model-authored patch on this host, "
    "as you, with your environment and network"
)


@dataclass
class VerifyResult:
    verified: bool
    exit_code: int          # 0 / 1 / 2
    reasons: list[str]
    rebuilt_tree_sha256: str
    expected_tree_sha256: str
    command: str
    command_exit: int | None
    duration_s: float
    #: sha256 of the `diff.patch` this verification read, so `ninny verdict` can tell a verification of
    #: this patch from one of a patch that has since been replaced. Empty when there was no patch.
    patch_sha256: str = ""
    #: One human line per stage that ran, in order. Kept on the result rather than printed here so
    #: the function stays callable from a test without capturing stdout.
    stages: list[str] = field(default_factory=list)
    #: Where the acceptance command ran, resolved: "none" (on the host) or "bwrap".
    sandbox: str = "none"
    #: Extra paths bound read-only into bwrap, in addition to the task's / repository's own.
    binds: list[str] = field(default_factory=list)


class _Stop(Exception):
    """End verification here with this exit code; the reason is already on the result."""


def verify_run(run_dir: Path, *, timeout: int = 600, out: Path | None = None,
               sandbox: str = "auto", bwrap_path: str | None = None,
               bind: list[str] | None = None) -> VerifyResult:
    """Rebuild `run_dir`'s handback from its starting point and run its acceptance command on it.

    Writes `verify.json` and `verify.log` beside the run whenever the run directory exists, whatever
    the outcome: a verification that left no record is indistinguishable from one never attempted.

    `sandbox` is "auto" (bwrap when `find_bwrap(bwrap_path)` finds one, otherwise "none"), "bwrap"
    (refused with exit 2 when there is no binary) or "none".

    SECURITY: with "none" the acceptance command runs the patch's code on the host, as the caller,
    and a `NO SANDBOX` warning goes to stderr before it starts. With "bwrap" it runs inside
    bubblewrap, which limits what it can see and write -- no more than that is claimed.
    """
    started = time.monotonic()
    run_dir = Path(run_dir).expanduser().resolve()
    result = VerifyResult(verified=False, exit_code=EXIT_CANNOT, reasons=[],
                          rebuilt_tree_sha256="", expected_tree_sha256="", command="",
                          command_exit=None, duration_s=0.0)
    captured: list[str] = []
    try:
        _verify(run_dir, timeout, out, result, captured, sandbox, bwrap_path, bind)
    except _Stop:
        pass
    result.verified = result.exit_code == EXIT_VERIFIED
    result.duration_s = round(time.monotonic() - started, 3)
    if run_dir.is_dir():
        _write_record(run_dir, result, timeout, "".join(captured))
    return result


# ------------------------------------------------------------------ the steps
def _verify(run_dir: Path, timeout: int, out: Path | None, result: VerifyResult,
            captured: list[str], sandbox: str, bwrap_path: str | None,
            bind: list[str] | None) -> None:
    def stop(code: int, *reasons: str) -> None:
        result.exit_code = code
        result.reasons.extend(reasons)
        raise _Stop

    # The sandbox is settled before anything else, so a requested bwrap that is not there ends the
    # verification before a tree is copied or a command is run -- not after the rebuild, and never
    # by quietly falling back to the host.
    kind, refusal = resolve_sandbox(sandbox, bwrap_path)
    if kind:
        result.sandbox = kind
    if refusal:
        stop(EXIT_CANNOT, refusal)

    # Inputs come from trajectory.json, never result.json: the verdict-facing subset does not carry
    # the `run` block, so a verifier reading it would have nothing to rebuild from.
    trajectory = run_dir / "trajectory.json"
    if not trajectory.is_file():
        stop(EXIT_CANNOT, "no trajectory.json")
    try:
        record = json.loads(trajectory.read_text())
    except (OSError, json.JSONDecodeError) as error:
        stop(EXIT_CANNOT, f"no trajectory.json: unreadable ({error})")
    run = record.get("run") if isinstance(record, dict) else None
    if not isinstance(run, dict):
        stop(EXIT_CANNOT, "trajectory.json has no run block")

    task_root = str(run.get("task_root") or "")
    base_sha = str(run.get("base_sha") or "")
    expected = str(run.get("handback_tree_sha256") or "")

    patch = run_dir / "diff.patch"
    if not patch.is_file():
        stop(EXIT_CANNOT, "no diff.patch")
    result.patch_sha256 = hashlib.sha256(patch.read_bytes()).hexdigest()
    if not expected:
        stop(EXIT_CANNOT, "record has no handback_tree_sha256")
    result.expected_tree_sha256 = expected
    if not task_root:
        stop(EXIT_CANNOT, "record has no task_root")

    root = (Path(out).expanduser() if out else
            Path(tempfile.gettempdir()) / "ninny-verify" / run_dir.name).resolve()
    # Scratch inside the run would put the rebuilt tree, its build output and a staged oracle into
    # the record being verified -- and a second verify would then find them there.
    if root == run_dir or run_dir in root.parents:
        stop(EXIT_CANNOT, f"scratch root {root} is inside the run directory")
    root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="verify-", dir=root))
    tree = scratch / "tree"
    worktree_repo: str | None = None
    try:
        if base_sha:
            result.stages.append(f"record: repository run of {task_root} at {base_sha}")
            added = subprocess.run(
                ["git", "-C", task_root, "worktree", "add", "--detach", str(tree), base_sha],
                capture_output=True, text=True)
            if added.returncode != 0:
                stop(EXIT_CANNOT,
                     f"base commit unavailable: {added.stderr.strip()[:200] or 'git worktree add failed'}")
            worktree_repo = task_root
            result.stages.append(f"rebuild: worktree at {base_sha}")
            task = None
            # A worktree's `.git` is a file pointing into the repository; without the repository
            # bound, git inside the sandbox cannot resolve the tree at all.
            binds = [task_root]
        else:
            try:
                task = load_task(task_root)
            except ConfigError as error:
                stop(EXIT_CANNOT, f"task unavailable: {error}")
            result.stages.append(f"record: task run of {task.name} ({task.root})")
            # The run recorded its starting tree's digest. A task edited since then is no longer the
            # start the patch was written against, and replaying onto it would blame the run for the
            # edit -- so that is "cannot verify", not "failed".
            started_from = str(run.get("tree_sha256") or "")
            if started_from and tree_digest(task.tree_src) != started_from:
                stop(EXIT_CANNOT, f"the task's starting tree has changed since the run "
                                  f"(recorded {started_from}, now {tree_digest(task.tree_src)})")
            shutil.copytree(task.tree_src, tree, symlinks=True)
            result.stages.append("rebuild: copied the task's starting tree")
            binds = task.sandbox_binds
        binds = _extra_binds(binds, bind, stop)
        result.binds = list(binds)

        applied, how = apply_patch(patch, tree)
        if not applied:
            result.stages.append(f"patch: does not apply ({how})")
            stop(EXIT_FAILED, "patch does not apply")
        result.stages.append(f"patch: applies ({how})")

        rebuilt = tree_digest(tree)
        result.rebuilt_tree_sha256 = rebuilt
        if rebuilt != expected:
            result.stages.append(f"tree: rebuilt {rebuilt}, handback {expected} -- no match")
            stop(EXIT_FAILED, f"rebuilt tree does not match the handback "
                              f"(rebuilt {rebuilt}, handback {expected})")
        result.stages.append(f"tree: rebuilt {rebuilt} matches the handback")

        try:
            box = build_sandbox(kind, bwrap_path, share_net=False, binds=binds)
        except SandboxError as error:
            stop(EXIT_CANNOT, str(error))

        if task is not None:
            if not task.oracle_cmd:
                stop(EXIT_CANNOT, "task declares no oracle_cmd")
            result.command = task.oracle_cmd
            work = _stage(task, tree, scratch / "stage")
            _announce(box, work, result, stop)
            began = time.monotonic()
            try:
                code, output = _run_oracle(task, work, timeout=timeout, sandbox=box)
            except subprocess.TimeoutExpired as expired:
                captured.append(_text(expired.stdout) + _text(expired.stderr))
                _timed_out(result, timeout, stop)
            captured.append(output)
        else:
            command = str(run.get("test_cmd") or "")
            if not command:
                stop(EXIT_CANNOT, "record has no test_cmd")
            result.command = command
            _announce(box, tree, result, stop)
            began = time.monotonic()
            try:
                done = box.run(command, tree, timeout)
            except subprocess.TimeoutExpired as expired:
                captured.append(_text(expired.stdout) + _text(expired.stderr))
                _timed_out(result, timeout, stop)
            code = done.returncode
            captured.append((done.stdout or "") + (done.stderr or ""))

        result.command_exit = code
        result.stages.append(f"acceptance: `{result.command}` exit {code} "
                             f"({time.monotonic() - began:.1f}s)")
        if code != 0:
            stop(EXIT_FAILED, f"acceptance command exited {code}")
        result.exit_code = EXIT_VERIFIED
    finally:
        _cleanup(scratch, worktree_repo, tree, result)
        try:
            root.rmdir()  # only when empty: a caller's --out may hold other things
        except OSError:
            pass


def resolve_sandbox(sandbox: str, bwrap_path: str | None) -> tuple[str, str]:
    """Where the acceptance command will run, settled before anything is copied: (kind, refusal).

    `kind` is "bwrap" or "none" ("" for an unknown name); `refusal` is "" when the command can run
    there, otherwise the exit-2 reason. "auto" is bwrap when `find_bwrap(bwrap_path)` finds a binary
    and the host otherwise; an explicit "bwrap" with no binary is refused, never quietly downgraded.
    Shared by `verify` and `verify-patch`, so the two doors cannot disagree about it.
    """
    if sandbox == "auto":
        kind = "bwrap" if find_bwrap(bwrap_path) else "none"
    elif sandbox in ("none", "bwrap"):
        kind = sandbox
    else:
        return "", f"unknown sandbox '{sandbox}'"
    if kind == "bwrap" and not find_bwrap(bwrap_path):
        try:
            build_sandbox("bwrap", bwrap_path)
        except SandboxError as error:
            return kind, str(error)
    return kind, ""


def _announce(box, workdir: Path, result: VerifyResult, stop) -> None:
    """Say where the acceptance command is about to run, and refuse a sandbox that cannot start.

    The host is announced on stderr, every time. A bwrap that is present but cannot start (user
    namespaces disabled, say) is probed first: otherwise every acceptance command would fail inside
    it and a working patch would read as a failing one -- a 1 for what is really a 2.
    """
    if box.name == "none":
        print(NO_SANDBOX_WARNING, file=sys.stderr)
        return
    ok, note = box.plan(workdir)
    if not ok:
        result.stages.append(f"sandbox: bubblewrap did not start ({note})")
        stop(EXIT_CANNOT, f"bubblewrap did not start: {note}")
    binds = ", ".join(box.binds) if box.binds else "none"
    result.stages.append(f"sandbox: bubblewrap ({box.binary}); network unshared; "
                         f"read-only extra binds: {binds}")


def _extra_binds(binds: list[str], extra: list[str] | None, stop) -> list[str]:
    """Add caller-named read-only binds. A missing path is a "cannot verify", not a later bwrap
    failure that reads as a failing patch: a toolchain under $HOME is common, and a typo in a
    --bind must not be blamed on the code under test."""
    out = list(binds)
    for raw in (extra or []):
        path = Path(raw).expanduser().resolve()
        if not path.exists():
            stop(EXIT_CANNOT, f"bind path does not exist: {path}")
        out.append(str(path))
    return out


def _timed_out(result: VerifyResult, timeout: int, stop) -> None:
    result.stages.append(f"acceptance: `{result.command}` cut off after {timeout}s")
    stop(EXIT_FAILED, f"acceptance command timed out after {timeout}s")


def apply_patch(patch: Path, tree: Path) -> tuple[bool, str]:
    """Apply `patch` inside `tree`: `git apply` first, `patch` as the fallback. (applied, how).

    Public because `ninny verify-patch` applies a caller's patch the same way: one definition of
    "applies", so a patch cannot verify through one door and fail through the other.
    """
    if patch.read_text(errors="replace") == NO_CHANGES:
        return True, "the run changed nothing"
    # A task's scratch tree is not a repository, and `git apply` run inside some OTHER repository's
    # subdirectory silently skips every path outside that subdirectory. The ceiling stops discovery
    # at the tree, so an enclosing repository (a --out under a checkout) can never be the one used.
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(tree.parent))
    git = subprocess.run(["git", "apply", "--binary", "--whitespace=nowarn", "-p1", str(patch)],
                         cwd=str(tree), capture_output=True, text=True, env=env)
    if git.returncode == 0:
        return True, "git apply"
    why = f"git apply: {git.stderr.strip()[:200]}"
    try:
        fallback = subprocess.run(["patch", "-p1", "--batch", "--forward", "--fuzz=0",
                                   "-i", str(patch)],
                                  cwd=str(tree), capture_output=True, text=True)
    except OSError as error:
        return False, f"{why}; patch: {error}"
    if fallback.returncode == 0:
        return True, "patch"
    return False, f"{why}; patch: {(fallback.stdout + fallback.stderr).strip()[:200]}"


def _cleanup(scratch: Path, repo: str | None, tree: Path, result: VerifyResult) -> None:
    """Remove the scratch tree, and unregister the worktree for a repository run.

    A cleanup failure is reported, never turned into a verification failure: the answer about the
    patch was already reached, and a stale registration is `git worktree prune`'s to clear.
    """
    if repo is not None:
        removed = subprocess.run(["git", "-C", repo, "worktree", "remove", "--force", str(tree)],
                                 capture_output=True, text=True)
        if removed.returncode != 0:
            note = (f"cleanup: could not remove the worktree {tree}: "
                    f"{removed.stderr.strip()[:200]} (run `git -C {repo} worktree prune`)")
            result.stages.append(note)
            print(f"ninny verify: {note}", file=sys.stderr)
    shutil.rmtree(scratch, ignore_errors=True)


def _text(value) -> str:
    """A `TimeoutExpired` carries whatever was read before the kill, as bytes, str or None."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return value


def _write_record(run_dir: Path, result: VerifyResult, timeout: int, output: str) -> None:
    """`verify.json` and `verify.log` beside the run. Both are rewritten on every verification, so a
    log from an earlier attempt can never sit next to a verdict it did not produce."""
    payload = {
        "verified": result.verified,
        "exit": result.exit_code,
        "reasons": result.reasons,
        "expected_tree_sha256": result.expected_tree_sha256,
        "rebuilt_tree_sha256": result.rebuilt_tree_sha256,
        "patch_sha256": result.patch_sha256,
        "command": result.command,
        "command_exit": result.command_exit,
        "duration_s": result.duration_s,
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "timeout": timeout,
        "sandbox": result.sandbox,
        "binds": result.binds,
    }
    try:
        (run_dir / "verify.json").write_text(json.dumps(payload, indent=2) + "\n")
        (run_dir / "verify.log").write_text(output)
    except OSError as error:
        print(f"ninny verify: could not write the verification record into {run_dir}: {error}",
              file=sys.stderr)
