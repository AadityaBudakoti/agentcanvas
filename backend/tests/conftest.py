import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentcanvas.settings import Settings


def _git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True,
                   capture_output=True)


@pytest.fixture
def repo(tmp_path) -> Path:
    """A small repo with one LF file and one CRLF file."""
    root = tmp_path / "repos" / "demo"
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    (root / "app.py").write_bytes(b"def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n")
    (root / "win.txt").write_bytes(b"line one\r\nline two\r\n")
    (root / "README.md").write_bytes(b"# demo\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


@pytest.fixture
def settings(tmp_path, repo) -> Settings:
    sb = tmp_path / "sandbox"
    sb.mkdir()
    return Settings(
        database_url=os.getenv("AGENTCANVAS_TEST_DSN", ""), env="dev", host="127.0.0.1", port=8000,
        allowed_repo_roots=[str(repo.parent)], sandbox_root=sb,
        sandbox_image_allowlist=["python:3.12-slim"],
        providers_file=Path(__file__).resolve().parents[2] / "config" / "providers.yaml",
        max_run_cost_usd=5.0, dry_run_delivery=True, protected_branches=["main", "master"],
        branch_prefix="agentcanvas/", allowed_origins=["http://localhost:5173"],
    )


if sys.platform == "win32":
    # psycopg async cannot run on Windows' default Proactor loop.
    @pytest.fixture(scope="session")
    def event_loop_policy():
        return asyncio.WindowsSelectorEventLoopPolicy()
