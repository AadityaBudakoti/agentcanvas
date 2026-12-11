"""Builds the repository context a model sees.

v0 never showed the model any file contents, so search/replace blocks could not match.
v1 sends: a capped file tree + the files matching the node's `contextGlobs`, within a
token budget. Secret-bearing files are never sent to any provider.
"""
from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path

from .edits import is_sensitive_path
from .repo import git_ok

CHARS_PER_TOKEN = 3.5
MAX_TREE_ENTRIES = 1500
MAX_SINGLE_FILE = 200_000


async def build_context(ws: Path, globs: list[str], token_budget: int) -> tuple[str, list[str]]:
    files = (await git_ok(["ls-files", "-z"], cwd=ws)).decode("utf-8", "replace").split("\0")
    files = [f for f in files if f]
    tree = files[:MAX_TREE_ENTRIES]
    parts = ["### REPOSITORY FILE TREE" + (" (truncated)" if len(files) > len(tree) else ""), "\n".join(tree)]

    budget = int(token_budget * CHARS_PER_TOKEN)
    used = sum(len(p) for p in parts)
    included: list[str] = []
    for rel in files:
        if not any(fnmatch(rel, g) for g in globs) or is_sensitive_path(rel):
            continue
        path = ws / rel
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\0" in raw[:4096] or len(raw) > MAX_SINGLE_FILE:
            continue
        block = f"### FILE: {rel}\n{raw.decode('utf-8', 'replace')}"
        if used + len(block) > budget:
            parts.append(f"### NOTE: context budget reached; skipped remaining matches after {rel}")
            break
        parts.append(block)
        used += len(block)
        included.append(rel)
    return "\n\n".join(parts), included
