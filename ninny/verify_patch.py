"""`ninny verify-patch`: prove a patch Ninny did not produce applies to a named base and passes a gate.

`ninny verify <run>` replays a run Ninny recorded. This is the other door, for the common case where
the patch came from somewhere else -- Hermes drives Claude Code, Claude Code writes `fix.diff`, and
somebody has to show that diff applies to a named commit and that the repository's own acceptance
command passes on the result before anyone applies it. Deliberately narrow: a repository, a base
commit, a patch file and a command. No model, no run record, no `trajectory.json`, no verdict.

Without `--expect-tree`, `verified` means exactly "the patch applies to the base and the command
exits 0" -- nothing about a handback, because there is none to compare against. With it, the rebuilt
tree's `tree_digest` must also equal the digest the caller supplied.

The exit code is the API, the same as `verify`: 0 verified, 1 verification ran and failed, 2 it could
not be run. A 2 is never a failing patch.

SECURITY: the patch is untrusted code, and the acceptance command executes it. The command runs inside
bubblewrap by default when a binary is found (`sandbox="auto"`), with no network and the repository
bound read-only; that limits what the command can see and write, it does not make the patch safe.
With `sandbox="none"` the command runs ON THE HOST, as the caller, and `NO SANDBOX` is printed to
stderr every time. Either way, `verified` never means "this patch was safe to run".
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from ninny.artifacts import tree_digest
from ninny.sandbox import SandboxError, build_sandbox
from ninny.verify import (EXIT_CANNOT, EXIT_FAILED, EXIT_VERIFIED, _announce, _cleanup, _text,
                          apply_patch, resolve_sandbox)

__all__ = ["EXIT_CANNOT", "EXIT_FAILED", "EXIT_VERIFIED", "PatchResult", "record_paths",
           "verify_patch"]


@dataclass
class PatchResult:
    verified: bool
    exit_code: int          # 0 / 1 / 2
    reasons: list[str]
    repo: str
    base_sha: str           # the full commit the base resolved to, or what was asked for if it did not
    patch_sha256: str
    tree_sha256: str        # `tree_digest` of the rebuilt tree; "" when it was never rebuilt
    expected_tree_sha256: str
    command: str
    command_exit: int | None
    duration_s: float
    sandbox: str            # "none" (on the host) or "bwrap"
    binds: list[str] = field(default_factory=list)  # read-only paths given to bwrap
    stages: list[str] = field(default_factory=list)
    patch: str = ""
    record: str = ""        # where `<patch>.verify.json` was written; "" when it could not be


class _Stop(Exception):
    """End verification here with this exit code; the reason is already on the result."""


def record_paths(patch: Path, record_dir: Path | None = None) -> tuple[Path, Path]:
    """`<patch>.verify.json` and `<patch>.verify.log`, beside the patch unless `record_dir` is given."""
    patch = Path(patch)
    where = Path(record_dir) if record_dir is not None else patch.parent
    return where / f"{patch.name}.verify.json", where / f"{patch.name}.verify.log"


def verify_patch(repo: Path | str, base: str, patch: Path | str, test_cmd: str, *,
                 expect_tree: str | None = None, timeout: int = 600, out: Path | None = None,
                 sandbox: str = "auto", bwrap_path: str | None = None,
                 bind: list[str] | None = None, record_dir: Path | None = None) -> PatchResult:
    """Apply `patch` to a worktree of `repo` at `base` and run `test_cmd` there.

    Writes `<patch>.verify.json` and `<patch>.verify.log` whatever the outcome, exit 2 included, as
    long as the directory they go in exists: a verification that left no record is
    indistinguishable from one never attempted.
    """
    started = time.monotonic()
    repo_path = Path(repo).expanduser().resolve()
    patch_path = Path(patch).expanduser().resolve()
    result = PatchResult(verified=False, exit_code=EXIT_CANNOT, reasons=[], repo=str(repo_path),
                         base_sha=str(base or ""), patch_sha256="", tree_sha256="",
                         expected_tree_sha256=str(expect_tree or ""), command=str(test_cmd or ""),
                         command_exit=None, duration_s=0.0, sandbox="none",
                         patch=str(patch_path))
    captured: list[str] = []
    try:
        _verify(repo_path, str(base or ""), patch_path, str(test_cmd or ""), expect_tree,
                timeout, out, sandbox, bwrap_path, bind, result, captured)
    except _Stop:
        pass
    result.verified = result.exit_code == EXIT_VERIFIED
    result.duration_s = round(time.monotonic() - started, 3)
    record, log = record_paths(patch_path, Path(record_dir).expanduser().resolve()
                               if record_dir is not None else None)
    _write_record(record, log, result, timeout, "".join(captured))
    return result


# ------------------------------------------------------------------ the steps
def _git(*argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *argv], capture_output=True, text=True)


def _verify(repo: Path, base: str, patch: Path, test_cmd: str, expect_tree: str | None,
            timeout: int, out: Path | None, sandbox: str, bwrap_path: str | None,
            bind: list[str] | None, result: PatchResult, captured: list[str]) -> None:
    def stop(code: int, *reasons: str) -> None:
        result.exit_code = code
        result.reasons.extend(reasons)
        raise _Stop

    # 1. The inputs. A repository is named by its top level: `git diff` writes paths relative to it,
    # and a worktree's `.git` points into it, so that is the directory the sandbox has to see.
    if not repo.is_dir():
        stop(EXIT_CANNOT, f"not a git repository: {repo}")
    top = _git("-C", str(repo), "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
        stop(EXIT_CANNOT, f"not a git repository: {repo}")
    repo = Path(top.stdout.strip()).resolve()
    result.repo = str(repo)
    if not patch.is_file():
        stop(EXIT_CANNOT, f"no such patch file: {patch}")
    result.patch_sha256 = hashlib.sha256(patch.read_bytes()).hexdigest()
    if not test_cmd.strip():
        stop(EXIT_CANNOT, "no --test-cmd: the acceptance command is required")

    # 2. The base, which must still be a commit. Recorded as the full sha it resolved to, so the
    # record says which commit was meant even when the caller wrote `HEAD` or an abbreviation.
    if not base or _git("-C", str(repo), "cat-file", "-e", f"{base}^{{commit}}").returncode != 0:
        stop(EXIT_CANNOT, f"base commit unavailable: {base}")
    resolved = _git("-C", str(repo), "rev-parse", "--verify", f"{base}^{{commit}}")
    if resolved.returncode == 0 and resolved.stdout.strip():
        result.base_sha = resolved.stdout.strip()
    result.stages.append(f"input: {repo} at {result.base_sha}, patch {patch} "
                         f"(sha256 {result.patch_sha256[:16]})")

    # 3. The sandbox, settled exactly as `verify` settles it and before anything is copied: a
    # requested bwrap that is not there runs nothing and never falls back to the host.
    kind, refusal = resolve_sandbox(sandbox, bwrap_path)
    if kind:
        result.sandbox = kind
    if refusal:
        stop(EXIT_CANNOT, refusal)

    # 4. Scratch, outside both the repository and the patch's directory: inside the first it would
    # be a stray directory in the tree under test, inside the second it would sit in the record.
    root = (Path(out).expanduser() if out else
            Path(tempfile.gettempdir()) / "ninny-verify-patch" / patch.stem).resolve()
    for where, what in ((repo, "the repository"), (patch.parent, "the patch's directory")):
        if root == where or where in root.parents:
            stop(EXIT_CANNOT, f"scratch root {root} is inside {what}")
    root.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="verify-patch-", dir=root))
    tree = scratch / "tree"
    worktree_repo: str | None = None
    try:
        added = _git("-C", str(repo), "worktree", "add", "--detach", str(tree), result.base_sha)
        if added.returncode != 0:
            stop(EXIT_CANNOT, f"base commit unavailable: "
                              f"{added.stderr.strip()[:200] or 'git worktree add failed'}")
        worktree_repo = str(repo)
        result.stages.append(f"rebuild: worktree at {result.base_sha}")

        # 5. The patch, applied exactly as `verify` applies a run's.
        applied, how = apply_patch(patch, tree)
        how = " ".join(how.split())  # git's and patch's stderr span lines; a stage is one line
        if not applied:
            result.stages.append(f"patch: does not apply ({how})")
            stop(EXIT_FAILED, "patch does not apply")
        result.stages.append(f"patch: applies ({how})")

        # 6. The digest, always recorded; compared only when the caller named one.
        rebuilt = tree_digest(tree)
        result.tree_sha256 = rebuilt
        if expect_tree:
            if rebuilt != expect_tree:
                result.stages.append(f"tree: rebuilt {rebuilt}, expected {expect_tree} -- no match")
                stop(EXIT_FAILED, "rebuilt tree does not match --expect-tree")
            result.stages.append(f"tree: rebuilt {rebuilt} matches --expect-tree")
        else:
            result.stages.append(f"tree: rebuilt {rebuilt} (no --expect-tree, so not compared)")

        # 7. The acceptance command, in the rebuilt worktree. The repository is bound read-only:
        # without it, git inside the sandbox cannot resolve the worktree at all. Caller-named binds
        # cover toolchains installed under $HOME, which bwrap otherwise hides.
        extra = []
        for raw in (bind or []):
            path = Path(raw).expanduser().resolve()
            if not path.exists():
                stop(EXIT_CANNOT, f"bind path does not exist: {path}")
            extra.append(str(path))
        binds = [str(repo), *extra]
        result.binds = binds
        try:
            box = build_sandbox(result.sandbox, bwrap_path, share_net=False, binds=binds)
        except SandboxError as error:
            stop(EXIT_CANNOT, str(error))
        _announce(box, tree, result, stop)
        if box.name == "none":
            result.stages.append("sandbox: NO SANDBOX -- the command runs on the host, as you")
        began = time.monotonic()
        try:
            done = box.run(test_cmd, tree, timeout)
        except subprocess.TimeoutExpired as expired:
            captured.append(_text(expired.stdout) + _text(expired.stderr))
            result.stages.append(f"acceptance: `{test_cmd}` cut off after {timeout}s")
            stop(EXIT_FAILED, f"acceptance command timed out after {timeout}s")
        captured.append((done.stdout or "") + (done.stderr or ""))
        result.command_exit = done.returncode
        result.stages.append(f"acceptance: `{test_cmd}` exit {done.returncode} "
                             f"({time.monotonic() - began:.1f}s)")

        # 8. Verified only on a zero.
        if done.returncode != 0:
            stop(EXIT_FAILED, f"acceptance command exited {done.returncode}")
        result.exit_code = EXIT_VERIFIED
    finally:
        # 9. A cleanup failure is a stage note (and a stderr line), never a verification failure.
        _cleanup(scratch, worktree_repo, tree, result)
        try:
            root.rmdir()  # only when empty: a caller's --out may hold other things
        except OSError:
            pass


def _write_record(record: Path, log: Path, result: PatchResult, timeout: int, output: str) -> None:
    """`<patch>.verify.json` and `<patch>.verify.log`, both rewritten every time, so a log from an
    earlier attempt can never sit beside a result it did not produce."""
    if not record.parent.is_dir():
        print(f"ninny verify-patch: no record written: {record.parent} is not a directory",
              file=sys.stderr)
        return
    result.record = str(record)
    payload = {
        "kind": "patch",
        "verified": result.verified,
        "exit": result.exit_code,
        "reasons": result.reasons,
        "repo": result.repo,
        "base_sha": result.base_sha,
        "patch": result.patch,
        "patch_sha256": result.patch_sha256,
        "tree_sha256": result.tree_sha256,
        "expected_tree_sha256": result.expected_tree_sha256,
        "command": result.command,
        "command_exit": result.command_exit,
        "duration_s": result.duration_s,
        "sandbox": result.sandbox,
        "binds": result.binds,
        "stages": result.stages,
        "verified_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "timeout": timeout,
        "record": str(record),
        "log": str(log),
    }
    try:
        record.write_text(json.dumps(payload, indent=2) + "\n")
        log.write_text(output)
    except OSError as error:
        result.record = ""
        print(f"ninny verify-patch: could not write the verification record {record}: {error}",
              file=sys.stderr)
