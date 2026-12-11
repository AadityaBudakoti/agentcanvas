"""FastAPI control plane: REST + replayable SSE + MCP mount. Loopback-only, single process."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import doctor, policy
from .engine import Services
from .events import EventHub
from .graph import GraphValidationError, schema_for_frontend, validate_graph
from .mcp_server import build_mcp
from .providers import CredentialBroker, Discovery, Registry
from .ratelimit import RatePool
from .redact import redactor
from .repo import RepoError, resolve_repo
from .runs import RunConflict, RunService, SystemHalted
from .settings import Settings, get_settings, new_token
from .store import Store, make_pool

log = logging.getLogger("agentcanvas.api")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def load_operator_token() -> str:
    """Env var wins; otherwise a token persisted in ~/.agentcanvas/operator_token (stable across restarts)."""
    env = os.getenv("AGENTCANVAS_OPERATOR_TOKEN")
    if env:
        return env
    path = Path.home() / ".agentcanvas" / "operator_token"
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    tok = new_token()
    path.write_text(tok, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return tok


class StartRunBody(BaseModel):
    graph: dict | None = None
    workflow_name: str | None = None
    goal: str = Field(default="", max_length=4000)
    repo_path: str | None = None


class SaveWorkflowBody(BaseModel):
    graph: dict
    repo_path: str | None = None


class DecisionBody(BaseModel):
    node_id: str
    diff_sha256: str
    approved: bool
    feedback: str = ""


def create_app(settings: Settings | None = None, generate_fn=None) -> FastAPI:
    """`generate_fn` lets tests swap the model call; production leaves it None."""
    s = settings or get_settings()
    token = load_operator_token()
    redactor.register(token)
    state: dict = {}

    # Build MCP app up-front (its session manager must exist before lifespan starts).
    runs_holder: dict = {}

    class _LazyRuns:  # MCP tools resolve the RunService created in lifespan
        def __getattr__(self, item):
            return getattr(runs_holder["runs"], item)

    mcp = build_mcp(_LazyRuns())  # type: ignore[arg-type]
    hostport = [f"127.0.0.1:{s.port}", f"localhost:{s.port}"]
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=hostport, allowed_origins=s.allowed_origins),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pool = make_pool(s.database_url)
        await pool.open(wait=True, timeout=15)
        store = Store(pool)
        await store.migrate()
        report = await doctor.run_checks(s, store, critical_only=True)
        failed = [c for c in report if c.critical and not c.ok]
        if failed:
            raise RuntimeError("Startup doctor failed: " + "; ".join(f"{c.name}: {c.detail}" for c in failed))
        checkpointer = AsyncPostgresSaver(pool)
        await checkpointer.setup()
        registry = Registry(s.providers_file)
        broker = CredentialBroker(registry)
        svc = Services(s, store, registry, broker, RatePool())
        if generate_fn:
            svc.generate_fn = generate_fn
        hub = EventHub(store)
        runs = RunService(svc, hub, checkpointer)
        runs_holder["runs"] = runs
        state.update(store=store, runs=runs, hub=hub, discovery=Discovery(registry, broker, s.ollama_url),
                     registry=registry)
        await runs.startup_recovery()
        print(f"\n[AgentCanvas v1] http://{s.host}:{s.port}  operator token: {token}\n", flush=True)
        async with mcp.session_manager.run():
            yield
        await runs.shutdown()
        await pool.close()

    app = FastAPI(title="AgentCanvas v1", lifespan=lifespan)
    app.add_middleware(CORSMiddleware, allow_origins=s.allowed_origins, allow_methods=["GET", "POST", "PUT"],
                       allow_headers=["Authorization", "Content-Type", "Last-Event-ID", "Mcp-Session-Id"])
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    def _authorized(header: str) -> bool:
        scheme, _, tok = header.partition(" ")
        return scheme.lower() == "bearer" and secrets.compare_digest(tok.encode(), token.encode())

    @app.middleware("http")
    async def guard(request: Request, call_next):
        origin = request.headers.get("origin")
        if origin and origin not in s.allowed_origins:
            return JSONResponse({"error": "invalid_origin"}, status_code=403)
        if request.url.path.startswith("/mcp") and not _authorized(request.headers.get("authorization", "")):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)

    async def operator(authorization: str = Header(default="")) -> str:
        if not _authorized(authorization):
            raise HTTPException(401, "Invalid or missing operator bearer token.")
        return "operator"

    def errors_to_http(exc: Exception) -> HTTPException:
        if isinstance(exc, GraphValidationError):
            return HTTPException(422, {"graph_errors": exc.errors})
        if isinstance(exc, policy.PolicyDenied):
            return HTTPException(403, {"policy": str(exc)})
        if isinstance(exc, RepoError):
            return HTTPException(400, {"repo": str(exc)})
        if isinstance(exc, SystemHalted):
            return HTTPException(503, {"halted": str(exc)})
        if isinstance(exc, RunConflict):
            return HTTPException(409, {"conflict": str(exc)})
        if isinstance(exc, KeyError):
            return HTTPException(404, {"not_found": str(exc)})
        if isinstance(exc, (ValueError, PermissionError)):
            return HTTPException(400, {"error": redactor.redact(str(exc))})
        log.exception("unhandled")
        return HTTPException(500, {"error": "internal error (see server log)"})

    @app.get("/api/health")
    async def health():
        store: Store = state["store"]
        return {"status": "ok", "halted": bool(await store.get_flag("halted", False))}

    @app.get("/api/schema", dependencies=[Depends(operator)])
    async def schema():
        return {"sockets": schema_for_frontend()}

    @app.get("/api/providers", dependencies=[Depends(operator)])
    async def providers():
        return {"providers": await state["discovery"].discover()}

    @app.get("/api/workflows", dependencies=[Depends(operator)])
    async def list_workflows():
        return {"workflows": await state["store"].list_workflows()}

    @app.get("/api/workflows/{name}", dependencies=[Depends(operator)])
    async def get_workflow(name: str):
        wf = await state["store"].get_workflow(name)
        if not wf:
            raise HTTPException(404, "Workflow not found.")
        return wf

    @app.put("/api/workflows/{name}", dependencies=[Depends(operator)])
    async def save_workflow(name: str, body: SaveWorkflowBody):
        try:
            validate_graph(body.graph)
            repo = str(resolve_repo(body.repo_path, s.allowed_repo_roots)) if body.repo_path else None
            sha = await state["store"].save_snapshot(body.graph)
            await state["store"].save_workflow(name, sha, repo)
        except Exception as exc:
            raise errors_to_http(exc) from None
        return {"name": name, "graph_sha256": sha}

    @app.post("/api/runs")
    async def start_run(body: StartRunBody, actor: str = Depends(operator)):
        try:
            graph, repo = body.graph, body.repo_path
            if graph is None:
                wf = await state["store"].get_workflow(body.workflow_name or "")
                if not wf:
                    raise KeyError("Provide `graph` or an existing `workflow_name`.")
                graph, repo = wf["definition"], repo or wf["repo_path"]
            return await state["runs"].start(graph_payload=graph, goal=body.goal, repo_path=repo,
                                             workflow_name=body.workflow_name, source="ui", actor=actor)
        except Exception as exc:
            raise errors_to_http(exc) from None

    @app.get("/api/runs", dependencies=[Depends(operator)])
    async def list_runs():
        return {"runs": await state["store"].list_runs()}

    @app.get("/api/runs/{run_id}", dependencies=[Depends(operator)])
    async def get_run(run_id: str):
        try:
            row = await state["store"].get_run(run_id)
        except Exception:
            row = None
        if not row:
            raise HTTPException(404, "Run not found.")
        return row

    @app.get("/api/runs/{run_id}/events", dependencies=[Depends(operator)])
    async def events(run_id: str, request: Request, after: int = 0,
                     last_event_id: str | None = Header(default=None)):
        try:
            if not await state["store"].get_run(run_id):
                raise HTTPException(404, "Run not found.")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(404, "Run not found.") from None
        hub: EventHub = state["hub"]
        cursor = int(last_event_id) if last_event_id and last_event_id.isdigit() else max(0, after)

        def frame(ev: dict) -> str:
            return f"id: {ev['seq']}\ndata: {json.dumps(ev, default=str)}\n\n"

        def is_end(ev: dict) -> bool:
            return ev.get("type") == "run" and ev.get("terminal") is True

        async def gen():
            nonlocal cursor
            sub = hub.subscribe(run_id)
            try:
                async def replay():
                    nonlocal cursor
                    while True:
                        page = await hub.replay_after(run_id, cursor)
                        for ev in page:
                            cursor = ev["seq"]
                            yield ev
                        if len(page) < 5000:
                            return
                async for ev in replay():
                    yield frame(ev)
                    if is_end(ev):
                        return
                while True:
                    if sub.lagged:
                        sub.lagged = False
                        async for ev in replay():
                            yield frame(ev)
                            if is_end(ev):
                                return
                    try:
                        batch = await asyncio.wait_for(sub.queue.get(), timeout=15)
                    except TimeoutError:
                        if await request.is_disconnected():
                            return
                        yield ": heartbeat\n\n"
                        continue
                    for ev in batch:
                        if ev["seq"] <= cursor:
                            continue
                        cursor = ev["seq"]
                        yield frame(ev)
                        if is_end(ev):
                            return
            finally:
                hub.unsubscribe(run_id, sub)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/artifacts/{sha}", dependencies=[Depends(operator)])
    async def artifact(sha: str):
        if not SHA256_RE.match(sha):
            raise HTTPException(400, "Bad SHA-256.")
        content = await state["store"].get_artifact(sha)
        if content is None:
            raise HTTPException(404, "Artifact not found.")
        return {"sha256": sha, "content": content}

    @app.post("/api/runs/{run_id}/decision")
    async def decide(run_id: str, body: DecisionBody, actor: str = Depends(operator)):
        try:
            return await state["runs"].decide(run_id, node_id=body.node_id, diff_sha256=body.diff_sha256,
                                              approved=body.approved, feedback=body.feedback, actor=actor)
        except Exception as exc:
            raise errors_to_http(exc) from None

    @app.post("/api/runs/{run_id}/recover")
    async def recover(run_id: str, actor: str = Depends(operator)):
        try:
            return await state["runs"].recover(run_id, actor)
        except Exception as exc:
            raise errors_to_http(exc) from None

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel(run_id: str, actor: str = Depends(operator)):
        try:
            return await state["runs"].cancel(run_id, actor)
        except Exception as exc:
            raise errors_to_http(exc) from None

    @app.post("/api/admin/halt")
    async def halt(actor: str = Depends(operator)):
        return await state["runs"].halt(actor)

    @app.post("/api/admin/unhalt")
    async def unhalt(actor: str = Depends(operator)):
        return await state["runs"].unhalt(actor)

    @app.get("/api/admin/rates", dependencies=[Depends(operator)])
    async def rates():
        return state["runs"].svc.rates.stats()

    app.mount("/mcp", mcp_app)
    return app
