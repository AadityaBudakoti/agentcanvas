"""Compiles a validated canvas graph into a LangGraph StateGraph and implements each node.

Typed socket values (no more "64-char string means artifact" heuristic from v0):
  TEXT        -> str
  DIFF        -> artifact sha256 (str), "" when empty
  APPROVAL    -> {"approved": True, "diff_sha256": str, "by": str}
  TEST_RESULT -> {"passed": bool, "diff_sha256": str, "exit_code": int}
"""
from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Callable, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from . import delivery, policy
from .backends import ModelCall, ProviderError, compose_prompt, generate
from .context_pack import build_context
from .diffs import changed_files, scan_risk_flags, three_way_merge
from .edits import EditError, apply_plan
from .graph import ValidatedGraph, worst_case_node_cost
from .providers import CredentialBroker, Registry
from .ratelimit import CircuitOpenError, RatePool
from .redact import redactor
from .repo import RepoError, apply_patch, clone_at, git_ok, staged_diff
from .sandbox import run_tests
from .settings import Settings
from .store import Store, canonical_json, sha256_text


def merge_outputs(left: dict, right: dict) -> dict:
    return {**left, **right}


class CanvasState(TypedDict):
    run_id: str
    goal: str
    repo_path: str
    base_sha: str
    outputs: Annotated[dict[str, dict[str, Any]], merge_outputs]


class NodeFailed(RuntimeError):
    pass


@dataclass
class Services:
    settings: Settings
    store: Store
    registry: Registry
    broker: CredentialBroker
    rates: RatePool
    emitters: dict[str, Callable[[dict], None]] = field(default_factory=dict)
    # test hook: replace the model call (used by the e2e test suite)
    generate_fn: Callable = generate

    def emit(self, run_id: str, node_id: str, status: str, log: str = "", **extra) -> None:
        fn = self.emitters.get(run_id)
        if fn:
            fn({"type": "node", "node_id": node_id, "status": status, "log": log, **extra})


def _inputs(g: ValidatedGraph, nid: str, state: CanvasState) -> dict[str, list[tuple[str, Any]]]:
    got: dict[str, list[tuple[str, Any]]] = {}
    for e in sorted(g.incoming[nid], key=lambda e: (e.source, e.sourceHandle)):
        val = state["outputs"].get(e.source, {}).get(e.sourceHandle)
        if val is None or val == "":
            continue
        got.setdefault(e.targetHandle, []).append((e.source, val))
    return got


async def _reset_workspace(ws: Path, upstream_diff: str | None) -> None:
    await git_ok(["reset", "-q", "--hard"], cwd=ws)
    await git_ok(["clean", "-fdq"], cwd=ws)
    if upstream_diff:
        ok, err = await apply_patch(ws, upstream_diff)
        if not ok:
            raise RepoError(f"Upstream diff no longer applies: {err[:300]}")


def compile_graph(g: ValidatedGraph, svc: Services, checkpointer):
    builder = StateGraph(CanvasState)

    def agent_runner(nid: str):
        data = g.nodes[nid].data

        async def run(state: CanvasState) -> dict:
            run_id = state["run_id"]
            if data.muted:
                svc.emit(run_id, nid, "muted", "Muted: produced no output.")
                return {"outputs": {nid: {}}}
            ins = _inputs(g, nid, state)
            upstream = {
                sock: "\n\n".join(f"[From {src}]\n{val}" for src, val in vals)
                for sock, vals in ins.items() if sock in ("CONTEXT", "TASK_SPEC")
            }
            up_diff = None
            if "CODE_DIFF" in ins:
                up_diff = await svc.store.get_artifact(ins["CODE_DIFF"][0][1])
            if data.bypassed:
                out = {"TEXT_RESPONSE": "\n\n".join(upstream.values())}
                if "CODE_DIFF" in ins:
                    out["CODE_DIFF"] = ins["CODE_DIFF"][0][1]
                svc.emit(run_id, nid, "bypassed", "Bypassed: inputs passed through.")
                return {"outputs": {nid: out}}

            spec = svc.registry.spec(data.provider)
            api_key = await asyncio.to_thread(svc.broker.get, data.provider)
            wants = g.wants_edits(nid)
            needs_ws = bool(state["repo_path"]) and (wants or data.contextGlobs or up_diff)
            ws_root = Path(tempfile.mkdtemp(prefix=f"agent_{run_id[:8]}_{nid}_", dir=svc.settings.sandbox_root)) if needs_ws else None
            ws = ws_root / "repo" if ws_root else None
            try:
                repo_ctx = ""
                if ws:
                    svc.emit(run_id, nid, "running", f"Cloning repo at {state['base_sha'][:10]}…")
                    await clone_at(Path(state["repo_path"]), state["base_sha"], ws, run_id=run_id)
                    if up_diff:
                        ok, err = await apply_patch(ws, up_diff)
                        if not ok:
                            raise NodeFailed(f"Upstream diff does not apply: {err[:300]}")
                    repo_ctx, files = await build_context(ws, data.contextGlobs, data.contextTokens)
                    svc.emit(run_id, nid, "running", f"Context: {len(files)} files.")
                instruction = data.prompt if not state["goal"] else f"Overall goal: {state['goal']}\n\n{data.prompt}"
                if up_diff:
                    instruction += "\n\nThe upstream changes are already applied to the files shown."
                prompt = compose_prompt(instruction, repo_ctx, upstream, wants)
                per_call_worst = (worst_case_node_cost(svc.registry, data) or 0.0) / 2
                ctrl = svc.rates.get(data.provider, spec.kind)
                text, diff, total_cost, total_tok = "", "", 0.0, 0

                for attempt in (1, 2):
                    spent, cap = await svc.store.spent(run_id)
                    policy.enforce("model_call", {"spent_usd": spent, "worst_case_call_usd": per_call_worst,
                                                  "max_cost_usd": cap})
                    svc.emit(run_id, nid, "queued", f"Waiting for {data.provider} slot (attempt {attempt})…")
                    await ctrl.acquire()
                    outcome = "neutral"
                    try:
                        svc.emit(run_id, nid, "running", f"Calling {data.provider}/{data.model}…")
                        res = await svc.generate_fn(ModelCall(
                            provider_id=data.provider, kind=spec.kind, model=data.model, prompt=prompt,
                            max_output_tokens=data.maxOutputTokens, want_edits=wants, api_key=api_key,
                            timeout_sec=data.timeoutSec, num_ctx=data.numCtx), svc.settings.ollama_url)
                        outcome = "success"
                    except ProviderError as exc:
                        outcome = "congestion" if exc.congestion else "neutral"
                        raise NodeFailed(str(exc)) from None
                    except EditError as exc:  # unparseable / invalid JSON from the model
                        if attempt == 2:
                            raise NodeFailed(f"Model output invalid after repair: {exc}") from None
                        prompt += f"\n\n### PREVIOUS ATTEMPT FAILED\n{exc}\nReturn valid JSON this time."
                        continue
                    finally:
                        await ctrl.release(outcome)

                    cost = svc.registry.cost(data.provider, data.model, res.input_tokens, res.output_tokens)
                    total_cost += cost
                    total_tok += res.input_tokens + res.output_tokens
                    if cost:
                        await svc.store.add_spend(run_id, cost)
                    text = res.text
                    if not wants:
                        break
                    try:
                        touched = apply_plan(ws, res.plan)
                        diff = await staged_diff(ws, state["base_sha"], run_id=run_id)
                        if not diff.strip():
                            raise EditError("The edits produced no change.")
                        svc.emit(run_id, nid, "running", f"Applied edits to {len(touched)} file(s).")
                        break
                    except (EditError, RepoError) as exc:
                        if attempt == 2:
                            raise NodeFailed(f"Edits failed after one repair attempt: {exc}") from None
                        svc.emit(run_id, nid, "running", f"Edit failed ({exc}); resetting and retrying once…")
                        await _reset_workspace(ws, up_diff)
                        prompt += f"\n\n### PREVIOUS ATTEMPT FAILED\n{exc}\nFix this and resend ALL edits."

                diff_sha = await svc.store.put_artifact(diff) if diff else ""
                svc.emit(run_id, nid, "completed", f"Done: {total_tok} tokens, ${total_cost:.4f}.",
                         tokens=total_tok, cost_usd=total_cost, diff_sha256=diff_sha,
                         files=changed_files(diff) if diff else [])
                return {"outputs": {nid: {"TEXT_RESPONSE": redactor.redact(text), "CODE_DIFF": diff_sha}}}
            except CircuitOpenError as exc:
                raise NodeFailed(str(exc)) from None
            finally:
                if ws_root:
                    shutil.rmtree(ws_root, ignore_errors=True)
        return run

    def merge_runner(nid: str):
        async def run(state: CanvasState) -> dict:
            run_id = state["run_id"]
            shas = [v for _, v in _inputs(g, nid, state).get("CODE_DIFF", [])]
            diffs = [await svc.store.get_artifact(s) or "" for s in shas]
            svc.emit(run_id, nid, "running", f"3-way merging {len(diffs)} diff(s) against base…")
            merged, conflicts = await three_way_merge(Path(state["repo_path"]), state["base_sha"], diffs,
                                                      svc.settings.sandbox_root, run_id=run_id)
            if conflicts:
                svc.emit(run_id, nid, "error", f"{len(conflicts)} conflict(s); nothing merged.", conflicts=conflicts)
                if any(e.sourceHandle == "CONFLICTS" for e in g.outgoing[nid]):
                    return {"outputs": {nid: {"CODE_DIFF": "", "CONFLICTS": json.dumps(conflicts)}}}
                raise NodeFailed(f"Merge conflict in {nid}: " + "; ".join(
                    ",".join(c["files"]) for c in conflicts))
            sha = await svc.store.put_artifact(merged) if merged else ""
            svc.emit(run_id, nid, "completed", "Merged cleanly.", diff_sha256=sha)
            return {"outputs": {nid: {"CODE_DIFF": sha, "CONFLICTS": ""}}}
        return run

    def test_runner(nid: str):
        data = g.nodes[nid].data

        async def run(state: CanvasState) -> dict:
            run_id = state["run_id"]
            ins = _inputs(g, nid, state).get("CODE_DIFF")
            if not ins:
                raise NodeFailed(f"{nid}: no diff to test (empty or conflicted upstream).")
            sha = ins[0][1]
            diff = await svc.store.get_artifact(sha) or ""
            svc.emit(run_id, nid, "running", f"Running tests in {data.image} (network off)…")
            out = await run_tests(run_id, nid, Path(state["repo_path"]), state["base_sha"], diff, data,
                                  svc.settings.sandbox_root, svc.settings.sandbox_image_allowlist)
            tail = out.log[-4000:]
            if not out.passed:
                svc.emit(run_id, nid, "error", f"{out.phase} failed (exit {out.exit_code}).", test_log=tail)
                raise NodeFailed(f"Tests failed in {nid} during {out.phase} (exit {out.exit_code}).")
            svc.emit(run_id, nid, "completed", "Tests passed.", test_log=tail, diff_sha256=sha)
            return {"outputs": {nid: {"CODE_DIFF": sha, "TEST_LOG": tail,
                                      "TEST_RESULT": {"passed": True, "diff_sha256": sha, "exit_code": 0}}}}
        return run

    def approval_runner(nid: str):
        async def run(state: CanvasState) -> dict:
            run_id = state["run_id"]
            ins = _inputs(g, nid, state)
            if not ins.get("CODE_DIFF"):
                raise NodeFailed(f"{nid}: nothing to approve (empty diff or upstream conflict).")
            sha = ins["CODE_DIFF"][0][1]
            test = ins.get("TEST_RESULT", [(None, None)])[0][1]
            if test and test.get("diff_sha256") != sha:
                raise NodeFailed(f"{nid}: test result is for a different diff.")
            diff = await svc.store.get_artifact(sha) or ""
            info = {"node_id": nid, "diff_sha256": sha, "risk_flags": scan_risk_flags(diff),
                    "files": changed_files(diff), "diff_bytes": len(diff.encode()), "tests": test}
            svc.emit(run_id, nid, "awaiting_approval", "Waiting for your review.",
                     **{k: v for k, v in info.items() if k != "node_id"})
            decision = interrupt(info)
            if not isinstance(decision, dict) or decision.get("diff_sha256") != sha:
                raise NodeFailed("Approval decision is not bound to this diff; refusing.")
            if not decision.get("approved"):
                svc.emit(run_id, nid, "error", f"Rejected: {decision.get('feedback', '')}")
                raise NodeFailed(f"Rejected at {nid}: {decision.get('feedback', '')}")
            svc.emit(run_id, nid, "completed", f"Approved by {decision.get('by', 'operator')}.")
            return {"outputs": {nid: {"CODE_DIFF": sha, "APPROVAL": {
                "approved": True, "diff_sha256": sha, "by": decision.get("by", "operator")}}}}
        return run

    def delivery_runner(nid: str):
        data = g.nodes[nid].data

        async def run(state: CanvasState) -> dict:
            run_id = state["run_id"]
            if data.muted:
                svc.emit(run_id, nid, "muted", "Delivery muted (nothing delivered).")
                return {"outputs": {nid: {}}}
            ins = _inputs(g, nid, state)
            sha = ins["CODE_DIFF"][0][1] if ins.get("CODE_DIFF") else ""
            approval = ins.get("APPROVAL", [(None, None)])[0][1]
            tests = ins.get("TEST_RESULT", [(None, None)])[0][1]
            s = svc.settings
            raw_branch = data.branchName or f"{run_id[:8]}-{nid}"
            branch = raw_branch if raw_branch.startswith(s.branch_prefix) else s.branch_prefix + raw_branch
            policy.enforce("delivery", {
                "branch": branch, "branch_prefix": s.branch_prefix, "protected_branches": s.protected_branches,
                "diff_sha256": sha, "approval": approval, "tests": tests,
                "require_tests": data.requireTests, "mode": data.mode,
            })
            diff = await svc.store.get_artifact(sha) or ""
            key = sha256_text(f"{run_id}:{nid}:{data.mode}:{sha}")
            req_hash = sha256_text(canonical_json({"branch": branch, "mode": data.mode, "diff": sha, "title": data.prTitle}))
            action, ext, attempt = await svc.store.reserve_effect(key, run_id, nid, data.mode, req_hash)
            if action == "skip":
                svc.emit(run_id, nid, "completed", f"Already delivered earlier: {ext}")
                return {"outputs": {nid: {}}}
            if action == "wait":
                raise NodeFailed("Another delivery attempt holds the lease; retry after it expires.")
            repo = Path(state["repo_path"])
            try:
                result = await delivery.find_local(repo, branch, key)
                if not result:
                    svc.emit(run_id, nid, "running", f"Creating branch {branch}…")
                    result = await delivery.create_local(repo, state["base_sha"], branch, diff, key,
                                                         data.prTitle, run_id, s.sandbox_root)
                if data.mode == "github_pr":
                    if s.dry_run_delivery:
                        result = f"dry-run-pr:{branch}"
                    else:
                        result = await delivery.find_pr(repo, branch, key) or await delivery.create_pr(
                            repo, branch, key, data.prTitle)
                if not await svc.store.complete_effect(key, attempt, result):
                    raise NodeFailed("Delivery lease was superseded by a newer attempt.")
            except Exception as exc:
                await svc.store.fail_effect(key, attempt, str(exc))
                raise
            await svc.store.audit("system", "delivered", {"result": result, "diff_sha256": sha,
                                                         "approved_by": (approval or {}).get("by")}, run_id, nid)
            svc.emit(run_id, nid, "completed", f"Delivered: {result}", result=result)
            return {"outputs": {nid: {}}}
        return run

    runners = {"agentNode": agent_runner, "mergeNode": merge_runner, "testNode": test_runner,
               "approvalGate": approval_runner, "deliveryNode": delivery_runner}
    for nid, n in g.nodes.items():
        builder.add_node(nid, runners[n.type](nid))

    # List-join: a node with several predecessors waits for ALL of them.
    for nid in g.nodes:
        preds = sorted({e.source for e in g.incoming[nid]})
        if not preds:
            builder.add_edge(START, nid)
        elif len(preds) == 1:
            builder.add_edge(preds[0], nid)
        else:
            builder.add_edge(preds, nid)
        if not g.outgoing[nid]:
            builder.add_edge(nid, END)
    return builder.compile(checkpointer=checkpointer)

