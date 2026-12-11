"""Repository guard + git helpers.

Fixes vs v0 draft:
* Containment uses os.path.commonpath on resolved, case-normalised paths (no string prefix tricks).
* Every clone is pinned to the run's base_sha (v0 cloned whatever HEAD was at node time).
* core.autocrlf=false is applied *during* clone/checkout (v0 set it after checkout, so on
  Windows every file was already CRLF-converted and diffs touched every line).
* Hooks are disabled for all git commands we run.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .proc import run_proc

SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")


class RepoError(ValueError):
    pass


def _norm(p: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(p)))


def path_within(child: str | Path, root: str | Path) -> bool:
    c, r = _norm(child), _norm(root)
    try:
        return os.path.commonpath([c, r]) == r
    except ValueError:  # different drives on Windows
        return False


def resolve_repo(repo_path: str, allowed_roots: list[str]) -> Path:
    if not repo_path:
        raise RepoError("Repository path is required.")
    try:
        rp = Path(repo_path).resolve(strict=True)
    except FileNotFoundError:
        raise RepoError(f"Repository path does not exist: {repo_path}") from None
    if not any(path_within(rp, root) for root in allowed_roots):
        raise RepoError(f"'{rp}' is outside ALLOWED_REPO_ROOTS.")
    if not (rp / ".git").exists():
        raise RepoError(f"'{rp}' is not a Git repository.")
    return rp


def _hooks_off() -> list[str]:
    return ["-c", f"core.hooksPath={'NUL' if os.name == 'nt' else '/dev/null'}"]


GIT_BASE = ["git", "-c", "core.autocrlf=false", "-c", "core.safecrlf=false"]


def git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"})
    return env


async def git(args: list[str], *, cwd: str | Path | None = None, timeout: float = 60.0,
              stdin: bytes | None = None, run_id: str | None = None,
              user_repo: bool = False) -> tuple[int, bytes, bytes]:
    """`user_repo=True` for commands on YOUR checkout: keep your own line-ending config.
    (Git for Windows defaults to autocrlf=true; forcing it off made every CRLF file look
    modified, so every real Windows repo was reported as dirty.)"""
    cmd = [*(["git"] if user_repo else GIT_BASE), *_hooks_off()]
    if cwd is not None:
        cmd += ["-C", str(cwd)]
    return await run_proc([*cmd, *args], env=git_env(), timeout=timeout, stdin=stdin, run_id=run_id)


async def git_ok(args: list[str], **kw) -> bytes:
    code, out, err = await git(args, **kw)
    if code != 0:
        raise RepoError(f"git {' '.join(args[:2])} failed: {err.decode('utf-8', 'replace').strip()[:400]}")
    return out


async def head_sha(repo: Path) -> str:
    return (await git_ok(["rev-parse", "HEAD"], cwd=repo, user_repo=True)).decode().strip()


async def is_clean(repo: Path) -> bool:
    out = await git_ok(["status", "--porcelain", "--untracked-files=no"], cwd=repo, user_repo=True)
    return not out.strip()


async def clone_at(repo: Path, base_sha: str, dest: Path, run_id: str | None = None) -> None:
    """Local clone (hard-linked objects, fast) checked out detached at base_sha, LF-exact."""
    if not SHA_RE.match(base_sha):
        raise RepoError(f"Invalid base SHA: {base_sha!r}")
    await git_ok(["clone", "--no-checkout", "-q", str(repo), str(dest)], timeout=300, run_id=run_id)
    await git_ok(["config", "core.autocrlf", "false"], cwd=dest)
    await git_ok(["checkout", "-q", "--detach", base_sha], cwd=dest, timeout=300, run_id=run_id)


async def staged_diff(ws: Path, base_sha: str, run_id: str | None = None) -> str:
    """Full binary-safe diff of the working tree vs base_sha (includes new files)."""
    await git_ok(["add", "-A"], cwd=ws, run_id=run_id)
    out = await git_ok(["diff", "--cached", "--binary", "--full-index", base_sha], cwd=ws, run_id=run_id)
    if len(out) > 1_000_000:
        raise RepoError("DIFF_TOO_LARGE: diff exceeds the 1 MB safety limit.")
    return out.decode("utf-8", "replace")


async def apply_patch(ws: Path, diff_text: str, *, three_way: bool = False, check: bool = False) -> tuple[bool, str]:
    args = ["apply", "--whitespace=nowarn"]
    if check:
        args.append("--check")
    if three_way:
        args += ["--3way", "--index"]
    args.append("-")
    code, _, err = await git(args, cwd=ws, stdin=diff_text.encode("utf-8"), timeout=60)
    return code == 0, err.decode("utf-8", "replace").strip()
