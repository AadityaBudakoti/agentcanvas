"""Preflight self-test. `agentcanvas doctor` runs everything; server startup runs the critical subset.

v0's policy canary sent `/tmp/../etc/passwd` to a rule that only did `startswith(root)` with
root = /tmp, so the "must deny" case was actually allowed and the doctor could never pass.
v1 tests the real attack shapes against the real rules.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import policy
from .proc import run_proc
from .settings import Settings
from .store import MIGRATIONS_DIR


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    critical: bool


def _policy_selftest(sandbox_root: Path) -> list[str]:
    root = str(sandbox_root)
    sibling = root.rstrip("/\\") + "-evil"
    fails = []
    base = {"image": "python:3.12-slim", "image_allowlist": ["python:3.12-slim"], "sandbox_root": root}
    cases = [
        ("prefix-sibling mount denied", "sandbox_run", {**base, "network": "none", "phase": "test", "mounts": [sibling]}, False),
        ("traversal mount denied", "sandbox_run", {**base, "network": "none", "phase": "test",
                                                   "mounts": [os.path.join(root, "..", "etc")]}, False),
        ("network during test denied", "sandbox_run", {**base, "network": "bridge", "phase": "test",
                                                       "mounts": [os.path.join(root, "x")]}, False),
        ("valid test mount allowed", "sandbox_run", {**base, "network": "none", "phase": "test",
                                                     "mounts": [os.path.join(root, "x")]}, True),
        ("unknown action denied", "launch_missiles", {}, False),
        ("malformed input denied", "delivery", {"branch": "agentcanvas/x"}, False),
        ("unapproved delivery denied", "delivery", {
            "branch": "agentcanvas/x", "branch_prefix": "agentcanvas/", "protected_branches": ["main"],
            "diff_sha256": "a" * 64, "approval": None, "tests": None, "require_tests": False,
            "mode": "local_branch"}, False),
        ("unpriced model denied", "workflow_queue", {"estimated_cost_usd": 0.0, "max_cost_usd": 5,
                                                     "unpriced_models": ["anthropic/x"]}, False),
    ]
    plog = logging.getLogger("agentcanvas.policy")
    old, plog.level = plog.level, logging.ERROR  # malformed-input case logs on purpose
    try:
        for label, action, data, expect in cases:
            if policy.evaluate(action, data).allow != expect:
                fails.append(label)
    finally:
        plog.setLevel(old)
    return fails


async def run_checks(s: Settings, store=None, critical_only: bool = False) -> list[Check]:
    out: list[Check] = []
    add = lambda *a: out.append(Check(*a))  # noqa: E731

    add("python", sys.version_info >= (3, 12), sys.version.split()[0], True)
    if sys.platform == "win32":
        loop = asyncio.get_running_loop()
        add("event loop", not type(loop).__name__.startswith("Proactor"), type(loop).__name__, True)

    git = shutil.which("git")
    ver = ""
    if git:
        _, o, _ = await run_proc(["git", "--version"], timeout=10)
        ver = o.decode().strip()
    m = re.search(r"(\d+)\.(\d+)", ver)
    add("git", bool(m and (int(m[1]), int(m[2])) >= (2, 30)), ver or "not found (need >= 2.30)", True)

    missing = [r for r in s.allowed_repo_roots if not Path(r).is_dir()]
    add("repo roots", not missing, "ok" if not missing else f"missing: {missing}", True)

    try:
        probe = Path(tempfile.mkdtemp(dir=s.sandbox_root))
        probe.rmdir()
        free_gb = shutil.disk_usage(s.sandbox_root).free / 1e9
        add("sandbox root", True, f"{s.sandbox_root} ({free_gb:.1f} GB free)", True)
        if free_gb < 5:
            add("disk headroom", False, f"only {free_gb:.1f} GB free (want >= 5)", False)
    except Exception as exc:
        add("sandbox root", False, f"not writable: {exc}", True)

    fails = _policy_selftest(s.sandbox_root)
    add("policy self-test", not fails, "all cases pass" if not fails else f"failed: {fails}", True)

    if store is not None:
        want = max(int(f.name.split("_", 1)[0]) for f in MIGRATIONS_DIR.glob("*.sql"))
        try:
            have = await store.schema_version()
            add("database schema", have == want, f"version {have} (expected {want})", True)
        except Exception as exc:
            add("database", False, str(exc)[:200], True)

    if critical_only:
        return out

    try:
        s.providers_file.read_text(encoding="utf-8")
        add("providers.yaml", True, str(s.providers_file), False)
    except Exception as exc:
        add("providers.yaml", False, str(exc), True)

    try:
        async with httpx.AsyncClient(timeout=2) as c:
            r = await c.get(f"{s.ollama_url}/api/tags")
            add("ollama", r.status_code == 200, f"{len(r.json().get('models', []))} models", False)
    except Exception:
        add("ollama", False, f"not reachable at {s.ollama_url} (optional)", False)

    if not shutil.which("docker"):
        add("docker", False, "not installed (needed only for test nodes)", False)
        return out
    code, _, err = await run_proc(["docker", "version", "--format", "{{.Server.Version}}"], timeout=20)
    add("docker daemon", code == 0, "running" if code == 0 else err.decode()[:120], False)
    if code != 0:
        return out
    image = s.sandbox_image_allowlist[0]
    code, _, _ = await run_proc(["docker", "image", "inspect", image], timeout=20)
    if code != 0:
        add("sandbox image", False, f"{image} not pulled (docker pull {image})", False)
        return out
    from .sandbox import docker_cmd
    ws = Path(tempfile.mkdtemp(prefix="doctor_", dir=s.sandbox_root))
    (ws / "repo").mkdir()
    script = ("touch /rootfs-probe 2>/dev/null && echo ROOT_RW || echo ROOT_RO; "
              "touch /work/repo/p && echo WORK_RW || echo WORK_RO; "
              "python3 -c \"import socket; socket.create_connection(('1.1.1.1',53),2)\" 2>/dev/null "
              "&& echo NET_ON || echo NET_OFF; "
              "[ -z \"$DATABASE_URL\" ] && echo ENV_CLEAN || echo ENV_LEAK")
    try:
        code, o, e = await run_proc(docker_cmd("ac-doctor", "doctor", image, ws, "none", "1", "256m", script),
                                    timeout=90)
        txt = o.decode()
        good = all(t in txt for t in ("ROOT_RO", "WORK_RW", "NET_OFF", "ENV_CLEAN"))
        add("sandbox smoke test", good, " ".join(txt.split()) or e.decode()[:120], False)
    finally:
        await run_proc(["docker", "rm", "-f", "ac-doctor"], timeout=20)
        shutil.rmtree(ws, ignore_errors=True)
    return out
