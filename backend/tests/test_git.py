"""Git-backed tests: LF-exact clones, merge fail-closed, delivery idempotency."""
import subprocess

import pytest

from agentcanvas import delivery
from agentcanvas.diffs import three_way_merge
from agentcanvas.edits import apply_plan, parse_plan
from agentcanvas.repo import clone_at, head_sha, resolve_repo, staged_diff, RepoError


async def _diff_for(repo, tmp, base, edits, name):
    ws = tmp / name
    await clone_at(repo, base, ws)
    apply_plan(ws, parse_plan({"edits": edits}))
    return await staged_diff(ws, base)


async def test_clone_is_byte_exact_even_with_autocrlf(repo, tmp_path, monkeypatch):
    subprocess.run(["git", "config", "core.autocrlf", "true"], cwd=repo, check=True)
    base = await head_sha(repo)
    ws = tmp_path / "ws"
    await clone_at(repo, base, ws)
    assert (ws / "app.py").read_bytes().count(b"\r\n") == 0
    assert await staged_diff(ws, base) == ""


async def test_merge_clean_and_conflict(repo, tmp_path):
    base = await head_sha(repo)
    d1 = await _diff_for(repo, tmp_path, base, [{"op": "replace", "path": "app.py", "search": "a - b", "replace": "a + b"}], "w1")
    d2 = await _diff_for(repo, tmp_path, base, [{"op": "replace", "path": "README.md", "search": "# demo", "replace": "# Demo"}], "w2")
    d3 = await _diff_for(repo, tmp_path, base, [{"op": "replace", "path": "app.py", "search": "a - b", "replace": "b + a"}], "w3")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    merged, conflicts = await three_way_merge(repo, base, [d1, d2], scratch)
    assert not conflicts and "a + b" in merged and "# Demo" in merged
    merged, conflicts = await three_way_merge(repo, base, [d1, d3], scratch)
    assert merged == "" and conflicts and conflicts[0]["files"] == ["app.py"]


async def test_repo_guard(repo, tmp_path):
    with pytest.raises(RepoError):
        resolve_repo(str(tmp_path), [str(repo.parent)])
    sibling = tmp_path / "repos-evil"
    sibling.mkdir()
    with pytest.raises(RepoError):
        resolve_repo(str(sibling), [str(repo.parent)])
    assert resolve_repo(str(repo), [str(repo.parent)]) == repo.resolve()


async def test_local_delivery_is_idempotent(repo, tmp_path):
    base = await head_sha(repo)
    d = await _diff_for(repo, tmp_path, base, [{"op": "replace", "path": "app.py", "search": "a - b", "replace": "a + b"}], "w")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    branch, key = "agentcanvas/t1", "k" * 64
    assert await delivery.find_local(repo, branch, key) is None
    assert await delivery.create_local(repo, base, branch, d, key, "Fix add", "run1", scratch) == f"branch:{branch}"
    assert await delivery.find_local(repo, branch, key) == f"branch:{branch}"  # reconcile, no duplicate
    with pytest.raises(delivery.DeliveryConflict):
        await delivery.find_local(repo, branch, "z" * 64)
    # user's checkout untouched
    assert subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True).stdout == b""
    assert b"a + b" not in (repo / "app.py").read_bytes()


async def test_windows_autocrlf_repo_is_clean(tmp_path):
    """Git for Windows default: core.autocrlf=true, CRLF on disk, LF in the index.
    The user's checkout must read as clean, and our clone must still be LF-exact."""
    root = tmp_path / "repos" / "win"
    root.mkdir(parents=True)
    run = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                    cwd=root, check=True, capture_output=True)
    run("init", "-q", "-b", "main")
    run("config", "core.autocrlf", "true")
    (root / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    run("add", "-A")
    run("commit", "-q", "-m", "init")
    import os, time
    later = time.time() + 5
    os.utime(root / "a.txt", (later, later))  # defeat git's stat cache: force a content re-check
    from agentcanvas.repo import is_clean
    assert await is_clean(root)
    ws = tmp_path / "clone"
    await clone_at(root, await head_sha(root), ws)
    assert (ws / "a.txt").read_bytes() == b"one\ntwo\n"
