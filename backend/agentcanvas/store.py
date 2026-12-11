"""PostgreSQL persistence (psycopg 3 only; v0 mixed asyncpg and psycopg).

The same pool backs LangGraph's AsyncPostgresSaver and everything below.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .redact import redactor

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"
TERMINAL = ("completed", "failed", "cancelled", "policy_blocked")


def make_pool(dsn: str) -> AsyncConnectionPool:
    return AsyncConnectionPool(
        dsn, min_size=2, max_size=10, open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class IdempotencyConflictError(RuntimeError):
    pass


class Store:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    async def _exec(self, sql: str, *params) -> None:
        async with self.pool.connection() as c:
            await c.execute(sql, params)

    async def _one(self, sql: str, *params) -> dict | None:
        async with self.pool.connection() as c:
            cur = await c.execute(sql, params)
            return await cur.fetchone()

    async def _all(self, sql: str, *params) -> list[dict]:
        async with self.pool.connection() as c:
            cur = await c.execute(sql, params)
            return await cur.fetchall()

    # ---- migrations -------------------------------------------------------
    async def migrate(self) -> list[int]:
        applied = []
        async with self.pool.connection() as c:
            async with c.transaction():
                await c.execute("SELECT pg_advisory_xact_lock(727274)")
                await c.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                                "version INT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
                done = {r["version"] for r in await (await c.execute("SELECT version FROM schema_migrations")).fetchall()}
                for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
                    v = int(f.name.split("_", 1)[0])
                    if v in done:
                        continue
                    await c.execute(f.read_text(encoding="utf-8"), prepare=False)  # multi-statement file
                    await c.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (v,))
                    applied.append(v)
        return applied

    async def schema_version(self) -> int:
        row = await self._one("SELECT coalesce(max(version), 0) AS v FROM schema_migrations")
        return int(row["v"]) if row else 0

    # ---- snapshots, workflows, artifacts ----------------------------------
    async def save_snapshot(self, definition: dict) -> str:
        canon = canonical_json(definition)
        sha = sha256_text(canon)
        await self._exec("INSERT INTO graph_snapshots (sha256, definition) VALUES (%s, %s::jsonb) "
                         "ON CONFLICT (sha256) DO NOTHING", sha, canon)
        return sha

    async def get_snapshot(self, sha: str) -> dict | None:
        row = await self._one("SELECT definition FROM graph_snapshots WHERE sha256 = %s", sha)
        return row["definition"] if row else None

    async def save_workflow(self, name: str, graph_sha: str, repo_path: str | None) -> None:
        await self._exec(
            "INSERT INTO workflows (name, graph_sha256, repo_path) VALUES (%s, %s, %s) "
            "ON CONFLICT (name) DO UPDATE SET graph_sha256 = EXCLUDED.graph_sha256, "
            "repo_path = EXCLUDED.repo_path, updated_at = now()", name, graph_sha, repo_path)

    async def get_workflow(self, name: str) -> dict | None:
        return await self._one(
            "SELECT w.name, w.repo_path, w.graph_sha256, g.definition FROM workflows w "
            "JOIN graph_snapshots g ON g.sha256 = w.graph_sha256 WHERE w.name = %s", name)

    async def list_workflows(self) -> list[dict]:
        return await self._all("SELECT name, repo_path, graph_sha256, updated_at FROM workflows ORDER BY name")

    async def put_artifact(self, content: str) -> str:
        sha = sha256_text(content)
        await self._exec("INSERT INTO artifacts (sha256, content, size_bytes) VALUES (%s, %s, %s) "
                         "ON CONFLICT (sha256) DO NOTHING", sha, content, len(content.encode("utf-8")))
        return sha

    async def get_artifact(self, sha: str) -> str | None:
        row = await self._one("SELECT content FROM artifacts WHERE sha256 = %s", sha)
        return row["content"] if row else None

    # ---- runs & budget ----------------------------------------------------
    async def create_run(self, *, run_id: str, workflow_name: str | None, graph_sha: str, base_sha: str | None,
                         repo_path: str | None, goal: str, source: str, status: str,
                         estimated: float, max_cost: float, failure_reason: str | None = None) -> None:
        await self._exec(
            "INSERT INTO runs (id, workflow_name, graph_sha256, base_sha, repo_path, goal, source, status, "
            "estimated_cost_usd, max_cost_usd, failure_reason, completed_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CASE WHEN %s THEN now() END)",
            run_id, workflow_name, graph_sha, base_sha, repo_path, goal, source, status,
            Decimal(str(estimated)), Decimal(str(max_cost)), failure_reason, status in TERMINAL)

    async def get_run(self, run_id: str) -> dict | None:
        return await self._one("SELECT * FROM runs WHERE id = %s", run_id)

    async def list_runs(self, limit: int = 50) -> list[dict]:
        return await self._all("SELECT id, workflow_name, status, spent_cost_usd, estimated_cost_usd, "
                               "started_at, completed_at, failure_reason FROM runs ORDER BY started_at DESC LIMIT %s", limit)

    async def set_status(self, run_id: str, status: str, reason: str | None = None) -> None:
        await self._exec(
            "UPDATE runs SET status = %s, failure_reason = %s, updated_at = now(), "
            "completed_at = CASE WHEN %s THEN now() ELSE NULL END WHERE id = %s",
            status, redactor.redact(reason) if reason else None, status in TERMINAL, run_id)

    async def spent(self, run_id: str) -> tuple[float, float]:
        row = await self._one("SELECT spent_cost_usd, max_cost_usd FROM runs WHERE id = %s", run_id)
        return float(row["spent_cost_usd"]), float(row["max_cost_usd"])

    async def add_spend(self, run_id: str, usd: float) -> float:
        row = await self._one("UPDATE runs SET spent_cost_usd = spent_cost_usd + %s, updated_at = now() "
                              "WHERE id = %s RETURNING spent_cost_usd", Decimal(str(usd)), run_id)
        return float(row["spent_cost_usd"])

    async def mark_orphans_interrupted(self) -> int:
        async with self.pool.connection() as c:
            cur = await c.execute("UPDATE runs SET status = 'interrupted', updated_at = now(), "
                                  "failure_reason = 'Server stopped while running' WHERE status = 'running'")
            return cur.rowcount

    # ---- human decisions (consume-once) -------------------------------------
    async def record_decision(self, run_id: str, interrupt_id: str, node_id: str, diff_sha: str,
                              decision: dict, actor: str) -> bool:
        row = await self._one(
            "INSERT INTO interrupt_decisions (run_id, interrupt_id, node_id, diff_sha256, decision, decided_by) "
            "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING run_id",
            run_id, interrupt_id, node_id, diff_sha, Jsonb(decision), actor)
        return row is not None

    async def get_decision(self, run_id: str, interrupt_id: str) -> dict | None:
        row = await self._one("SELECT decision FROM interrupt_decisions WHERE run_id = %s AND interrupt_id = %s",
                              run_id, interrupt_id)
        return row["decision"] if row else None

    # ---- fenced side effects --------------------------------------------------
    async def reserve_effect(self, key: str, run_id: str, node_id: str, effect_type: str,
                             request_hash: str, lease_sec: float = 600.0) -> tuple[str, str | None, int]:
        """('execute', None, attempt) | ('skip', external_id, 0) | ('wait', None, 0)."""
        row = await self._one(
            """
            INSERT INTO side_effects (idempotency_key, run_id, node_id, effect_type, request_hash,
                                      status, attempt, lease_expires_at)
            VALUES (%s, %s, %s, %s, %s, 'pending', 1, now() + make_interval(secs => %s))
            ON CONFLICT (idempotency_key) DO UPDATE
               SET status = 'pending', attempt = side_effects.attempt + 1,
                   lease_expires_at = now() + make_interval(secs => %s), last_error = NULL
             WHERE side_effects.request_hash = EXCLUDED.request_hash
               AND (side_effects.status = 'failed'
                    OR (side_effects.status = 'pending' AND side_effects.lease_expires_at < now()))
            RETURNING attempt
            """, key, run_id, node_id, effect_type, request_hash, lease_sec, lease_sec)
        if row:
            return "execute", None, int(row["attempt"])
        cur = await self._one("SELECT status, external_id, request_hash FROM side_effects WHERE idempotency_key = %s", key)
        if cur["request_hash"] != request_hash:
            raise IdempotencyConflictError(f"Idempotency key {key[:12]}… reused with a different request.")
        if cur["status"] == "succeeded":
            return "skip", cur["external_id"], 0
        return "wait", None, 0

    async def complete_effect(self, key: str, attempt: int, external_id: str) -> bool:
        async with self.pool.connection() as c:
            cur = await c.execute(
                "UPDATE side_effects SET status = 'succeeded', external_id = %s, completed_at = now() "
                "WHERE idempotency_key = %s AND attempt = %s AND status = 'pending'", (external_id, key, attempt))
            return cur.rowcount == 1

    async def fail_effect(self, key: str, attempt: int, error: str) -> None:
        await self._exec("UPDATE side_effects SET status = 'failed', last_error = %s "
                         "WHERE idempotency_key = %s AND attempt = %s AND status = 'pending'",
                         redactor.redact(error)[:2000], key, attempt)

    # ---- audit & flags -------------------------------------------------------
    async def audit(self, actor: str, action: str, payload: dict, run_id: str | None = None,
                    node_id: str | None = None) -> None:
        safe = json.loads(redactor.redact(json.dumps(payload, default=str)))
        await self._exec("INSERT INTO audit_log (run_id, node_id, actor, action, payload) VALUES (%s, %s, %s, %s, %s)",
                         run_id, node_id, actor, action, Jsonb(safe))

    async def get_flag(self, key: str, default: Any = None) -> Any:
        row = await self._one("SELECT value FROM system_flags WHERE key = %s", key)
        return row["value"] if row else default

    async def set_flag(self, key: str, value: Any) -> None:
        await self._exec("INSERT INTO system_flags (key, value) VALUES (%s, %s) ON CONFLICT (key) "
                         "DO UPDATE SET value = EXCLUDED.value, updated_at = now()", key, Jsonb(value))
