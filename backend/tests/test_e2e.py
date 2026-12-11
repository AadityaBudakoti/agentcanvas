"""End-to-end against a real Postgres (set AGENTCANVAS_TEST_DSN). The model is faked; git,
LangGraph checkpoints, approvals, recovery and delivery are real."""
import asyncio
import os
import subprocess
import uuid

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from agentcanvas import policy
from agentcanvas.backends import ModelResult
from agentcanvas.edits import parse_plan
from agentcanvas.engine import Services
from agentcanvas.events import EventHub
from agentcanvas.providers import CredentialBroker, Registry
from agentcanvas.ratelimit import RatePool
from agentcanvas.runs import RunConflict, RunService
from agentcanvas.store import Store, make_pool

DSN = os.getenv("AGENTCANVAS_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTCANVAS_TEST_DSN not set")

CALLS: list[str] = []
RUNNERS: list = []


async def fake_generate(call, _url):
    CALLS.append(call.prompt)
    p = call.prompt
    if "fix add" in p:
        e = {"op": "replace", "path": "app.py", "search": "return a - b", "replace": "return a + b"}
    elif "docs" in p:
        e = {"op": "replace", "path": "README.md", "search": "# demo", "replace": "# Demo project"}
    elif "clash" in p:
        e = {"op": "replace", "path": "app.py", "search": "return a - b", "replace": "return b + a"}
    elif "flaky" in p:
        good = "PREVIOUS ATTEMPT FAILED" in p
        e = {"op": "replace", "path": "app.py", "search": "return a - b" if good else "does not exist",
             "replace": "return a + b"}
    else:
        return ModelResult("plain text answer", None, 10, 5)
    plan = parse_plan({"summary": "done", "edits": [e]})
    return ModelResult(plan.summary, plan, 100, 50)


def graph(p1="fix add", p2="docs"):
    return {
        "nodes": [
            {"id": "a1", "type": "agentNode", "data": {"model": "m", "prompt": p1, "contextGlobs": ["*.py"]}},
            {"id": "a2", "type": "agentNode", "data": {"model": "m", "prompt": p2}},
            {"id": "merge", "type": "mergeNode", "data": {}},
            {"id": "gate", "type": "approvalGate", "data": {}},
            {"id": "ship", "type": "deliveryNode", "data": {"requireTests": False, "branchName": f"t-{uuid.uuid4().hex[:6]}"}},
        ],
        "edges": [
            {"source": "a1", "sourceHandle": "CODE_DIFF", "target": "merge", "targetHandle": "CODE_DIFF"},
            {"source": "a2", "sourceHandle": "CODE_DIFF", "target": "merge", "targetHandle": "CODE_DIFF"},
            {"source": "merge", "sourceHandle": "CODE_DIFF", "target": "gate", "targetHandle": "CODE_DIFF"},
            {"source": "gate", "sourceHandle": "CODE_DIFF", "target": "ship", "targetHandle": "CODE_DIFF"},
            {"source": "gate", "sourceHandle": "APPROVAL", "target": "ship", "targetHandle": "APPROVAL"},
        ],
    }


@pytest.fixture
async def env(settings):
    pool = make_pool(DSN)
    await pool.open(wait=True)
    store = Store(pool)
    await store.migrate()
    await store.set_flag("halted", False)
    saver = AsyncPostgresSaver(pool)
    await saver.setup()
    reg = Registry(settings.providers_file)
    svc = Services(settings, store, reg, CredentialBroker(reg), RatePool(), generate_fn=fake_generate)
    runs = RunService(svc, EventHub(store), saver)
    RUNNERS.clear()
    RUNNERS.append(runs)
    yield runs, store, svc, saver
    await runs.shutdown()
    await pool.close()


async def wait_status(store, run_id, want, timeout=30, runs=None):
    for _ in range(timeout * 10):
        row = await store.get_run(run_id)
        if row["status"] in want or row["status"] in ("failed", "policy_blocked", "cancelled"):
            for svc in RUNNERS:  # let the detached driver flush its final event batch
                while run_id in svc.tasks:
                    await asyncio.sleep(0.05)
            return row
        await asyncio.sleep(0.1)
    raise AssertionError(f"status stuck at {row['status']}: {row['failure_reason']}")


async def pending_sha(runs, run_id):
    ev = await runs.hub.replay_after(run_id, 0)
    return [e for e in ev if e.get("type") == "node" and e.get("status") == "awaiting_approval"][-1]["diff_sha256"]


async def test_full_pipeline_approve_and_deliver(env, repo):
    runs, store, svc, _ = env
    res = await runs.start(graph_payload=graph(), goal="improve", repo_path=str(repo), workflow_name=None,
                           source="ui", actor="t")
    rid = res["run_id"]
    row = await wait_status(store, rid, {"awaiting_approval"})
    assert row["status"] == "awaiting_approval", row["failure_reason"]
    sha = await pending_sha(runs, rid)
    diff = await store.get_artifact(sha)
    assert "a + b" in diff and "# Demo project" in diff  # both branches merged (list-join)

    with pytest.raises(RunConflict, match="diff_changed"):
        await runs.decide(rid, node_id="gate", diff_sha256="0" * 64, approved=True, feedback="", actor="t")
    await runs.decide(rid, node_id="gate", diff_sha256=sha, approved=True, feedback="lgtm", actor="t")
    row = await wait_status(store, rid, {"completed", "failed"})
    assert row["status"] == "completed", row["failure_reason"]
    with pytest.raises(RunConflict):
        await runs.decide(rid, node_id="gate", diff_sha256=sha, approved=True, feedback="", actor="t")

    branches = subprocess.run(["git", "branch", "--list", "agentcanvas/*"], cwd=repo, capture_output=True, text=True).stdout
    assert "agentcanvas/t-" in branches
    events = await runs.hub.replay_after(rid, 0)
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))  # gap-free across resume
    assert events[-1]["type"] == "run" and events[-1]["terminal"] is True


async def test_merge_conflict_fails_closed(env, repo):
    runs, store, *_ = env
    res = await runs.start(graph_payload=graph("fix add", "clash"), goal="", repo_path=str(repo),
                           workflow_name=None, source="ui", actor="t")
    row = await wait_status(store, res["run_id"], {"failed", "completed", "awaiting_approval"})
    assert row["status"] == "failed" and "Merge conflict" in row["failure_reason"]


async def test_repair_loop_recovers_from_bad_edit(env, repo):
    runs, store, *_ = env
    CALLS.clear()
    res = await runs.start(graph_payload=graph("flaky", "docs"), goal="", repo_path=str(repo),
                           workflow_name=None, source="ui", actor="t")
    await wait_status(store, res["run_id"], {"awaiting_approval"})
    assert sum("flaky" in c for c in CALLS) == 2


async def test_unpriced_paid_model_is_policy_blocked(env, repo):
    runs, store, *_ = env
    g = graph()
    g["nodes"][0]["data"]["provider"] = "anthropic"
    with pytest.raises(policy.PolicyDenied, match="No price configured"):
        await runs.start(graph_payload=g, goal="", repo_path=str(repo), workflow_name=None, source="ui", actor="t")


async def test_dirty_repo_refused(env, repo):
    runs, *_ = env
    (repo / "app.py").write_text("changed")
    with pytest.raises(Exception, match="uncommitted"):
        await runs.start(graph_payload=graph(), goal="", repo_path=str(repo), workflow_name=None, source="ui", actor="t")


async def test_crash_recovery_and_seq_continuity(env, repo, settings):
    runs, store, svc, saver = env
    res = await runs.start(graph_payload=graph(), goal="", repo_path=str(repo), workflow_name=None,
                           source="ui", actor="t")
    rid = res["run_id"]
    await wait_status(store, rid, {"awaiting_approval"})
    sha = await pending_sha(runs, rid)
    n_before = len(await runs.hub.replay_after(rid, 0))

    # Simulate a restart: brand-new service objects (empty in-memory seq counters).
    await store.set_status(rid, "interrupted", "simulated crash")
    runs2 = RunService(svc, EventHub(store), saver)
    RUNNERS.append(runs2)
    assert (await runs2.recover(rid, "t"))["status"] == "awaiting_approval"
    await runs2.decide(rid, node_id="gate", diff_sha256=sha, approved=True, feedback="", actor="t")
    row = await wait_status(store, rid, {"completed", "failed"})
    assert row["status"] == "completed", row["failure_reason"]
    seqs = [e["seq"] for e in await runs2.hub.replay_after(rid, 0)]
    assert seqs == list(range(1, len(seqs) + 1)) and len(seqs) > n_before


async def test_halt_blocks_intake(env, repo):
    runs, store, *_ = env
    await runs.halt("t")
    with pytest.raises(Exception, match="halted"):
        await runs.start(graph_payload=graph(), goal="", repo_path=str(repo), workflow_name=None, source="ui", actor="t")
    await runs.unhalt("t")


async def test_concurrent_effect_reservation_executes_once(env, repo):
    runs, store, *_ = env
    res = await runs.start(graph_payload=graph(), goal="", repo_path=str(repo), workflow_name=None,
                           source="ui", actor="t")
    await wait_status(store, res["run_id"], {"awaiting_approval"})
    key = uuid.uuid4().hex
    results = await asyncio.gather(*[
        store.reserve_effect(key, res["run_id"], "ship", "local_branch", "h" * 64) for _ in range(50)])
    assert sum(1 for a, _, _ in results if a == "execute") == 1
    assert await store.complete_effect(key, 1, "branch:x")
    assert not await store.complete_effect(key, 1, "branch:y")  # fenced: second completion refused
    assert (await store.reserve_effect(key, res["run_id"], "ship", "local_branch", "h" * 64))[0] == "skip"
