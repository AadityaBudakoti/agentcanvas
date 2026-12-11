"""Delivery adapters with real reconciliation (`find_existing`).

local_branch (default, always real): commits the approved diff onto a new branch in your
  local repo without touching your working tree or current branch.
github_pr (opt-in): local_branch + `git push origin <branch>` + `gh pr create`. Honors
  AGENTCANVAS_DRY_RUN (default true) because it leaves your machine.

Every commit/PR carries `AgentCanvas-Key: <idempotency key>` so a retried delivery finds the
earlier result instead of creating a duplicate (v0's runbook promised this; the code did not
implement it).
"""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from .proc import run_proc
from .repo import RepoError, apply_patch, clone_at, git, git_env, git_ok

IDENTITY = ["-c", "user.name=AgentCanvas", "-c", "user.email=agentcanvas@localhost"]


class DeliveryConflict(RuntimeError):
    pass


def trailer(key: str) -> str:
    return f"AgentCanvas-Key: {key}"


async def _branch_exists(repo: Path, branch: str) -> bool:
    code, _, _ = await git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo, user_repo=True)
    return code == 0


async def find_local(repo: Path, branch: str, key: str) -> str | None:
    if not await _branch_exists(repo, branch):
        return None
    msg = (await git_ok(["log", "-1", "--format=%B", f"refs/heads/{branch}"], cwd=repo, user_repo=True)).decode()
    if trailer(key) in msg:
        return f"branch:{branch}"
    raise DeliveryConflict(f"Branch '{branch}' already exists and was not created by this delivery.")


async def create_local(repo: Path, base_sha: str, branch: str, diff_text: str, key: str,
                       title: str, run_id: str, scratch_root: Path) -> str:
    tmp = Path(tempfile.mkdtemp(prefix="deliver_", dir=scratch_root))
    try:
        ws = tmp / "repo"
        await clone_at(repo, base_sha, ws, run_id=run_id)
        ok, err = await apply_patch(ws, diff_text, three_way=False)
        if not ok:
            raise RepoError(f"Approved diff no longer applies to base: {err[:400]}")
        await git_ok(["add", "-A"], cwd=ws)
        body = f"{title}\n\nCreated by AgentCanvas run {run_id}.\n\n{trailer(key)}\n"
        await git_ok([*IDENTITY, "commit", "-q", "-F", "-"], cwd=ws, stdin=body.encode())
        # Non-force push: if someone created the branch meanwhile, this fails safe.
        await git_ok(["push", "-q", str(repo), f"HEAD:refs/heads/{branch}"], cwd=ws, run_id=run_id)
        return f"branch:{branch}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def _gh(args: list[str], repo: Path) -> str:
    if not shutil.which("gh"):
        raise RuntimeError("GitHub CLI (gh) not found; install it and run `gh auth login`.")
    code, out, err = await run_proc(["gh", *args], cwd=str(repo), env=git_env(), timeout=120)
    if code != 0:
        raise RuntimeError(f"gh {args[0]} {args[1] if len(args) > 1 else ''} failed: "
                           f"{err.decode('utf-8', 'replace')[:300]}")
    return out.decode("utf-8", "replace")


async def find_pr(repo: Path, branch: str, key: str) -> str | None:
    prs = json.loads(await _gh(["pr", "list", "--head", branch, "--state", "all", "--json", "url,body"], repo) or "[]")
    for pr in prs:
        if trailer(key) in (pr.get("body") or ""):
            return pr["url"]
    return None


async def default_base_branch(repo: Path) -> str:
    code, out, _ = await git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd=repo, user_repo=True)
    return out.decode().strip().removeprefix("origin/") if code == 0 and out.strip() else "main"


async def create_pr(repo: Path, branch: str, key: str, title: str) -> str:
    await git_ok(["push", "-q", "origin", f"refs/heads/{branch}:refs/heads/{branch}"], cwd=repo, timeout=120, user_repo=True)
    base = await default_base_branch(repo)
    body = f"Created by AgentCanvas after human approval.\n\n{trailer(key)}\n"
    return (await _gh(["pr", "create", "--head", branch, "--base", base, "--title", title, "--body", body], repo)).strip()
