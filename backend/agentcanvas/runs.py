"""Run lifecycle: start, drive (detached), approve/resume, recover, cancel, halt.

Every entry point (UI and MCP) goes through RunService.start(), so every run gets a `runs`
row, a pinned snapshot + base SHA, a cost-policy check and a detached driver. (v0's MCP tool
skipped all of that, so its runs broke foreign keys and bypassed the cost cap.)
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import uuid
from pathlib import Path

from langgraph.types import Command

from . import policy
from .engine import CanvasState, Services, compile_graph
from .events import EventHub, RunEmitter
from .graph import ValidatedGraph, estimate_run_cost, validate_graph
from .proc import cancel_run_processes
from .redact import redactor
from .repo import RepoError, head_sha, is_clean, resolve_repo
from .sandbox import remove_containers
from .store import TERMINAL

log = logging.getLogger("agentcanvas.runs")
MAX_SEGMENT_SEC = 2 * 3600  # wall clock per uninterrupted segment (approval waits don't count)


class RunConflict(RuntimeError):
    pass


class SystemHalted(RuntimeError):
    pass


class RunService:
    def __init__(self, svc: Services, hub: EventHub, checkpointer):
        self.svc, self.hub, self.checkpointer = svc, hub, checkpointer
        self.tasks: dict[str, asyncio.Task] = {}
        self._shutting_down = False

    # ---- helpers -------------------------------------------------------------
    @staticmethod
    def config(run_id: str) -> dict:
        return {"configurable": {"thread_id": run_id}, "recursion_limit": 200}

    async def _ensure_not_halted(self) -> None:
        if await self.svc.store.get_flag("halted", False):
            raise SystemHalted("System is halted. POST /api/admin/unhalt to resume intake.")

    async def _load_graph(self, run: dict) -> ValidatedGraph:
        definition = await self.svc.store.get_snapshot(run["graph_sha256"])
        return validate_graph(definition)

    # ---- start ---------------------------------------------------------------
    async def start(self, *, graph_payload: dict, goal: str, repo_path: str | None,
                    workflow_name: str | None, source: str, actor: str) -> dict:
        await self._ensure_not_halted()
        s, store = self.svc.settings, self.svc.store
        g = validate_graph(graph_payload)

        repo, base = None, None
        if g.needs_repo or repo_path:
            repo = resolve_repo(repo_path or "", s.allowed_repo_roots)
            policy.enforce("repo_access", {"repo_path": str(repo), "allowed_roots": s.allowed_repo_roots})
            if not await is_clean(repo):
                raise RepoError(f"'{repo}' has uncommitted changes to tracked files; commit or stash first.")
            base = await head_sha(repo)

        estimate, unpriced = estimate_run_cost(g, self.svc.registry)
        graph_sha = await store.save_snapshot(graph_payload)
        run_id = str(uuid.uuid4())
        decision = policy.evaluate("workflow_queue", {
            "estimated_cost_usd": estimate, "max_cost_usd": s.max_run_cost_usd, "unpriced_models": unpriced})
        common = dict(run_id=run_id, workflow_name=workflow_name, graph_sha=graph_sha, base_sha=base,
                      repo_path=str(repo) if repo else None, goal=goal, source=source,
                      estimated=estimate, max_cost=s.max_run_cost_usd)
        if not decision.allow:
            reason = "; ".join(decision.reasons)
            await store.create_run(**common, status="policy_blocked", failure_reason=reason)
            await store.audit(actor, "run_blocked", {"reasons": decision.reasons}, run_id)
            raise policy.PolicyDenied(reason)

        await store.create_run(**common, status="running")
        await store.audit(actor, "run_started", {"source": source, "estimate_usd": estimate}, run_id)
        initial: CanvasState = {"run_id": run_id, "goal": goal, "repo_path": str(repo) if repo else "",
                                "base_sha": base or "", "outputs": {}}
        self._spawn(run_id, g, initial)
        return {"run_id": run_id, "graph_sha256": graph_sha, "base_sha": base, "estimated_cost_usd": estimate}

    def _spawn(self, run_id: str, g: ValidatedGraph, inp) -> None:
        if run_id in self.tasks:
            raise RunConflict("Run is already executing.")
        graph = compile_graph(g, self.svc, self.checkpointer)
        self.tasks[run_id] = asyncio.create_task(self._drive(run_id, graph, inp), name=f"run-{run_id}")

    async def _drive(self, run_id: str, graph, inp) -> None:
        emitter = RunEmitter(self.hub, run_id)
        emitter.start()
        self.svc.emitters[run_id] = emitter.emit
        emitter.emit({"type": "run", "status": "running", "terminal": False})
        status, reason = "completed", None
        cfg = self.config(run_id)
        try:
            async with asyncio.timeout(MAX_SEGMENT_SEC):
                async for _ in graph.astream(inp, config=cfg, stream_mode="updates"):
                    pass
            snap = await graph.aget_state(cfg)
            if any(t.interrupts for t in snap.tasks):
                status = "awaiting_approval"
        except asyncio.CancelledError:
            if self._shutting_down:  # server stop is recoverable, not a user cancel
                status, reason = "interrupted", "Server stopped while running."
            else:
                status, reason = "cancelled", "Cancelled by operator."
        except TimeoutError:
            status, reason = "failed", f"Exceeded {MAX_SEGMENT_SEC}s wall-clock limit."
        except policy.PolicyDenied as exc:
            status, reason = "policy_blocked", str(exc)
        except Exception as exc:
            status, reason = "failed", redactor.redact(f"{type(exc).__name__}: {exc}")
            log.info("run %s failed: %s", run_id, reason)
        finally:
            await self.svc.store.set_status(run_id, status, reason)
            emitter.emit({"type": "run", "status": status, "reason": reason, "terminal": status in TERMINAL})
            await emitter.close()
            self.svc.emitters.pop(run_id, None)
            self.tasks.pop(run_id, None)
            if status != "completed":
                cancel_run_processes(run_id)
                await remove_containers(f"agentcanvas.run={run_id}")

    # ---- approval ------------------------------------------------------------
    async def decide(self, run_id: str, *, node_id: str, diff_sha256: str, approved: bool,
                     feedback: str, actor: str) -> dict:
        await self._ensure_not_halted()
        store = self.svc.store
        run = await store.get_run(run_id)
        if not run:
            raise KeyError("Run not found.")
        if run["status"] != "awaiting_approval" or run_id in self.tasks:
            raise RunConflict(f"Run is '{run['status']}', not awaiting approval.")
        g = await self._load_graph(run)
        graph = compile_graph(g, self.svc, self.checkpointer)
        snap = await graph.aget_state(self.config(run_id))
        pending = [i for t in snap.tasks for i in t.interrupts if i.value.get("node_id") == node_id]
        if not pending:
            raise RunConflict(f"No pending approval at node '{node_id}'.")
        intr = pending[0]
        if intr.value.get("diff_sha256") != diff_sha256:
            raise RunConflict("diff_changed_since_review: the SHA you reviewed is not the pending diff.")
        decision = {"diff_sha256": diff_sha256, "approved": approved, "feedback": feedback[:2000], "by": actor}
        if not await store.record_decision(run_id, intr.id, node_id, diff_sha256, decision, actor):
            raise RunConflict("This approval was already decided.")
        await store.audit(actor, "approved" if approved else "rejected",
                          {"diff_sha256": diff_sha256, "feedback": feedback}, run_id, node_id)
        await store.set_status(run_id, "running")
        self._spawn(run_id, g, Command(resume={intr.id: decision}))
        return {"run_id": run_id, "status": "running"}

    # ---- recovery after crash/restart ------------------------------------------
    async def recover(self, run_id: str, actor: str) -> dict:
        await self._ensure_not_halted()
        store = self.svc.store
        run = await store.get_run(run_id)
        if not run:
            raise KeyError("Run not found.")
        if run["status"] != "interrupted" or run_id in self.tasks:
            raise RunConflict(f"Only 'interrupted' runs can be recovered (this one is '{run['status']}').")
        g = await self._load_graph(run)
        graph = compile_graph(g, self.svc, self.checkpointer)
        snap = await graph.aget_state(self.config(run_id))
        interrupts = [i for t in snap.tasks for i in t.interrupts]
        await store.audit(actor, "recover", {}, run_id)
        if interrupts:
            decided = {}
            for i in interrupts:
                d = await store.get_decision(run_id, i.id)
                if d:
                    decided[i.id] = d
            if not decided:
                await store.set_status(run_id, "awaiting_approval")
                return {"run_id": run_id, "status": "awaiting_approval"}
            await store.set_status(run_id, "running")
            self._spawn(run_id, g, Command(resume=decided))
            return {"run_id": run_id, "status": "running"}
        await store.set_status(run_id, "running")
        if not snap.values:  # crashed before the first checkpoint: start from the pinned inputs
            inp: CanvasState = {"run_id": run_id, "goal": run["goal"], "repo_path": run["repo_path"] or "",
                                "base_sha": run["base_sha"] or "", "outputs": {}}
            self._spawn(run_id, g, inp)
        else:  # continue from the last checkpoint; in-flight nodes re-run, deliveries are fenced
            self._spawn(run_id, g, None)
        return {"run_id": run_id, "status": "running"}

    # ---- cancel / halt -------------------------------------------------------------
    async def cancel(self, run_id: str, actor: str) -> dict:
        task = self.tasks.get(run_id)
        if not task:
            raise KeyError("No active task for this run.")
        task.cancel()
        cancel_run_processes(run_id)
        await self.svc.store.audit(actor, "cancel", {}, run_id)
        return {"run_id": run_id, "status": "cancelling"}

    async def halt(self, actor: str) -> dict:
        await self.svc.store.set_flag("halted", True)
        tasks = list(self.tasks.items())
        for run_id, t in tasks:
            t.cancel()
            cancel_run_processes(run_id)
        if tasks:
            await asyncio.wait([t for _, t in tasks], timeout=20)
        await remove_containers("agentcanvas=1")
        await self.svc.store.audit(actor, "halt", {"cancelled": [r for r, _ in tasks]})
        return {"halted": True, "cancelled": len(tasks)}

    async def unhalt(self, actor: str) -> dict:
        await self.svc.store.set_flag("halted", False)
        await self.svc.store.audit(actor, "unhalt", {})
        return {"halted": False}

    async def startup_recovery(self) -> None:
        n = await self.svc.store.mark_orphans_interrupted()
        await remove_containers("agentcanvas=1")
        root: Path = self.svc.settings.sandbox_root
        marker = root / ".agentcanvas-root"
        if not any(root.iterdir()):
            marker.write_text("AgentCanvas scratch space. Contents are deleted on startup.\n")
        if marker.exists():  # only ever wipe a folder we created
            for child in root.iterdir():
                if child != marker:
                    shutil.rmtree(child, ignore_errors=True)
        else:
            log.warning("Sandbox root %s is not empty and has no marker; not cleaning it.", root)
        if n:
            log.warning("%d run(s) were running when the server stopped; marked 'interrupted'.", n)

    async def shutdown(self) -> None:
        self._shutting_down = True
        for run_id, t in list(self.tasks.items()):
            t.cancel()
            cancel_run_processes(run_id)
        if self.tasks:
            await asyncio.wait(list(self.tasks.values()), timeout=15)
