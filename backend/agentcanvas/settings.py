"""Single source of configuration. Read once, validated, never defaulted to insecure values."""
from __future__ import annotations

import os
import secrets
import tempfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _csv(name: str) -> list[str]:
    return [p.strip() for p in os.getenv(name, "").split(",") if p.strip()]


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    return default if raw is None else raw.strip().lower() in ("1", "true", "yes")


@dataclass(frozen=True)
class Settings:
    database_url: str
    env: str
    host: str
    port: int
    allowed_repo_roots: list[str]
    sandbox_root: Path
    sandbox_image_allowlist: list[str]
    providers_file: Path
    max_run_cost_usd: float
    dry_run_delivery: bool
    protected_branches: list[str]
    branch_prefix: str
    allowed_origins: list[str] = field(default_factory=list)
    ollama_url: str = "http://127.0.0.1:11434"

    @property
    def is_dev(self) -> bool:
        return self.env == "dev"


def load_dotenv(path: Path) -> None:
    """Minimal .env reader (KEY=VALUE, # comments). Never overrides variables already set."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():  # tolerate BOM (PowerShell 5)
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_dotenv(Path(os.getenv("AGENTCANVAS_ENV_FILE") or Path(__file__).resolve().parents[2] / ".env"))
    db = os.getenv("DATABASE_URL", "")
    if not db:
        raise RuntimeError("DATABASE_URL must be set (see .env.example). No default credentials are used.")
    roots = _csv("ALLOWED_REPO_ROOTS")
    if not roots:
        raise RuntimeError("ALLOWED_REPO_ROOTS must list at least one folder that contains your repos.")
    sandbox_root = Path(
        os.getenv("AGENTCANVAS_SANDBOX_ROOT") or Path(tempfile.gettempdir()) / "agentcanvas-ws"
    ).resolve()
    sandbox_root.mkdir(parents=True, exist_ok=True)
    here = Path(__file__).resolve().parents[2]
    return Settings(
        database_url=db,
        env=os.getenv("AGENTCANVAS_ENV", "prod").lower(),
        host="127.0.0.1",  # loopback only, by design
        port=int(os.getenv("AGENTCANVAS_PORT", "8000")),
        allowed_repo_roots=roots,
        sandbox_root=sandbox_root,
        sandbox_image_allowlist=_csv("SANDBOX_IMAGE_ALLOWLIST")
        or ["python:3.12-slim", "node:22-slim"],
        providers_file=Path(os.getenv("AGENTCANVAS_PROVIDERS_FILE") or here / "config" / "providers.yaml"),
        max_run_cost_usd=float(os.getenv("AGENTCANVAS_MAX_RUN_COST_USD", "5.0")),
        dry_run_delivery=_bool("AGENTCANVAS_DRY_RUN", True),
        protected_branches=_csv("PROTECTED_BRANCHES") or ["main", "master", "develop", "release"],
        branch_prefix=os.getenv("AGENTCANVAS_BRANCH_PREFIX", "agentcanvas/"),
        allowed_origins=_csv("ALLOWED_ORIGINS") or ["http://localhost:5173", "http://127.0.0.1:5173"],
        ollama_url=os.getenv("OLLAMA_URL", "http://127.0.0.1:11434"),
    )


def new_token() -> str:
    return secrets.token_urlsafe(32)
