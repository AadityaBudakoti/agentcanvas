"""Cross-platform subprocess runner.

* Never uses asyncio subprocess APIs, so the server can run on a SelectorEventLoop on
  Windows (required by psycopg async).
* Children get their own process group; timeout AND asyncio cancellation kill the
  whole tree (the v0 draft leaked the child when the awaiting task was cancelled).
* Output is drained by reader threads with a hard memory cap.
"""
from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import threading
from collections import defaultdict

LIVE_CHILDREN: dict[str, set[subprocess.Popen]] = defaultdict(set)
_LOCK = threading.Lock()


def _popen_kwargs() -> dict:
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


def kill_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def cancel_run_processes(run_id: str) -> None:
    with _LOCK:
        procs = list(LIVE_CHILDREN.get(run_id, ()))
    for p in procs:
        kill_process_tree(p)


def _drain(stream, sink: bytearray, cap: int) -> None:
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        room = cap - len(sink)
        if room > 0:
            sink.extend(chunk[:room])
    stream.close()


async def run_proc(
    cmd: list[str],
    *,
    run_id: str | None = None,
    stdin: bytes | None = None,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    timeout: float = 300.0,
    max_out: int = 5_000_000,
) -> tuple[int, bytes, bytes]:
    """Run a command; returns (returncode, stdout, stderr). Raises TimeoutError on timeout."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
        **_popen_kwargs(),
    )
    if run_id:
        with _LOCK:
            LIVE_CHILDREN[run_id].add(proc)

    out, err = bytearray(), bytearray()
    readers = [
        threading.Thread(target=_drain, args=(proc.stdout, out, max_out), daemon=True),
        threading.Thread(target=_drain, args=(proc.stderr, err, max_out), daemon=True),
    ]
    for t in readers:
        t.start()

    def _wait() -> int:
        if stdin is not None and proc.stdin:
            try:
                proc.stdin.write(stdin)
            except (BrokenPipeError, OSError):
                pass
            finally:
                proc.stdin.close()
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc)
            proc.wait(timeout=10)
            raise TimeoutError(f"Subprocess timed out after {timeout}s: {cmd[0]}")
        for t in readers:
            t.join(timeout=5)
        return rc

    try:
        rc = await asyncio.to_thread(_wait)
    except asyncio.CancelledError:
        kill_process_tree(proc)
        raise
    finally:
        if run_id:
            with _LOCK:
                LIVE_CHILDREN[run_id].discard(proc)
    return rc, bytes(out), bytes(err)
