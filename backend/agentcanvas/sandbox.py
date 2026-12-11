"""Hardened Docker runner for the only step that executes repository code: tests.

Two-phase design:
  1. setup  (network=bridge) runs on the *base commit only* (your own committed code),
     e.g. creating a venv / npm ci inside the workspace.
  2. test   (network=none) runs after the candidate diff is applied.
So agent-written code never runs with network access.

Fixes vs v0: killing the `docker` CLI never stopped the container; v1 names + labels every
container and always `docker rm -f`s it on timeout/cancel. Bind mounts use --mount (safe with
Windows drive letters). On Linux the container runs as your uid so it can write the mount.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import policy
from .proc import run_proc
from .redact import redactor
from .repo import RepoError, apply_patch, clone_at

LABEL = "agentcanvas=1"


class SandboxUnavailableError(RuntimeError):
    pass


@dataclass
class TestOutcome:
    passed: bool
    exit_code: int
    log: str
    phase: str  # "setup" | "test"


def _user_args() -> list[str]:
    if os.name == "nt":
        return []  # Docker Desktop bind mounts are writable without uid mapping
    return ["--user", f"{os.getuid()}:{os.getgid()}"]


def docker_cmd(name: str, run_id: str, image: str, mount_src: Path, network: str,
               cpus: str, memory: str, command: str) -> list[str]:
    return [
        "docker", "run", "--rm", "--name", name,
        "--label", LABEL, "--label", f"agentcanvas.run={run_id}",
        *_user_args(),
        "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--pids-limit", "512", f"--cpus={cpus}", f"--memory={memory}", f"--memory-swap={memory}",
        f"--network={network}",
        "--mount", f"type=bind,source={mount_src},target=/work",
        "-w", "/work/repo",
        "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "CI=1",
        image, "sh", "-c", command,
    ]


async def remove_containers(label: str) -> None:
    if not shutil.which("docker"):
        return
    code, out, _ = await run_proc(["docker", "ps", "-aq", "--filter", f"label={label}"], timeout=20)
    ids = out.decode().split()
    if code == 0 and ids:
        await run_proc(["docker", "rm", "-f", *ids], timeout=60)


async def _run_phase(run_id: str, node_id: str, phase: str, network: str, ws_root: Path,
                     cfg, sandbox_root: Path, allowlist: list[str], command: str) -> tuple[int, str]:
    policy.enforce("sandbox_run", {
        "image": cfg.image, "network": network, "phase": phase, "mounts": [str(ws_root)],
        "sandbox_root": str(sandbox_root), "image_allowlist": allowlist,
    })
    name = f"ac-{run_id[:8]}-{node_id}-{phase}-{uuid.uuid4().hex[:6]}"
    cmd = docker_cmd(name, run_id, cfg.image, ws_root, network, cfg.cpus, cfg.memory, command)
    try:
        code, out, err = await run_proc(cmd, run_id=run_id, timeout=cfg.timeoutSec, max_out=2_000_000)
    except TimeoutError:
        return 124, f"{phase} timed out after {cfg.timeoutSec}s"
    finally:
        await run_proc(["docker", "rm", "-f", name], timeout=30)  # no-op if --rm already did it
    text = (out + b"\n" + err).decode("utf-8", "replace")
    return code, redactor.redact(text[-20_000:])


async def run_tests(run_id: str, node_id: str, repo: Path, base_sha: str, diff_text: str, cfg,
                    sandbox_root: Path, allowlist: list[str]) -> TestOutcome:
    if not shutil.which("docker"):
        raise SandboxUnavailableError("Docker is not installed or not on PATH; tests cannot run.")
    ws_root = Path(tempfile.mkdtemp(prefix=f"test_{run_id[:8]}_{node_id}_", dir=sandbox_root))
    try:
        await clone_at(repo, base_sha, ws_root / "repo", run_id=run_id)
        if cfg.setupCommand:
            code, log = await _run_phase(run_id, node_id, "setup", "bridge", ws_root, cfg,
                                         sandbox_root, allowlist, cfg.setupCommand)
            if code != 0:
                return TestOutcome(False, code, log, "setup")
        ok, err = await apply_patch(ws_root / "repo", diff_text)
        if not ok:
            raise RepoError(f"Candidate diff does not apply to base: {err[:400]}")
        code, log = await _run_phase(run_id, node_id, "test", "none", ws_root, cfg,
                                     sandbox_root, allowlist, cfg.testCommand)
        return TestOutcome(code == 0, code, log, "test")
    finally:
        shutil.rmtree(ws_root, ignore_errors=True)
