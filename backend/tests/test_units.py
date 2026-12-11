"""Fast unit tests: policy, graph validation, edits, proc, rate limiter, redaction."""
import asyncio
import sys
import time

import pytest

from agentcanvas import doctor, policy
from agentcanvas.edits import EditError, apply_plan, parse_plan
from agentcanvas.graph import GraphValidationError, estimate_run_cost, validate_graph
from agentcanvas.proc import run_proc
from agentcanvas.providers import Registry
from agentcanvas.ratelimit import AIMDController, CircuitOpenError
from agentcanvas.redact import SecretRedactor
from agentcanvas.diffs import scan_risk_flags


# ---------- graph fixtures ----------
def pipeline(require_tests=True, with_test=True):
    nodes = [
        {"id": "a1", "type": "agentNode", "data": {"model": "m", "prompt": "fix add"}},
        {"id": "a2", "type": "agentNode", "data": {"model": "m", "prompt": "docs"}},
        {"id": "merge", "type": "mergeNode", "data": {}},
        {"id": "gate", "type": "approvalGate", "data": {}},
        {"id": "ship", "type": "deliveryNode", "data": {"requireTests": require_tests}},
    ]
    edges = [
        {"source": "a1", "sourceHandle": "CODE_DIFF", "target": "merge", "targetHandle": "CODE_DIFF"},
        {"source": "a2", "sourceHandle": "CODE_DIFF", "target": "merge", "targetHandle": "CODE_DIFF"},
        {"source": "gate", "sourceHandle": "CODE_DIFF", "target": "ship", "targetHandle": "CODE_DIFF"},
        {"source": "gate", "sourceHandle": "APPROVAL", "target": "ship", "targetHandle": "APPROVAL"},
    ]
    if with_test:
        nodes.append({"id": "test", "type": "testNode", "data": {"testCommand": "pytest -q"}})
        edges += [
            {"source": "merge", "sourceHandle": "CODE_DIFF", "target": "test", "targetHandle": "CODE_DIFF"},
            {"source": "test", "sourceHandle": "CODE_DIFF", "target": "gate", "targetHandle": "CODE_DIFF"},
            {"source": "test", "sourceHandle": "TEST_RESULT", "target": "gate", "targetHandle": "TEST_RESULT"},
            {"source": "test", "sourceHandle": "TEST_RESULT", "target": "ship", "targetHandle": "TEST_RESULT"},
        ]
    else:
        edges.append({"source": "merge", "sourceHandle": "CODE_DIFF", "target": "gate", "targetHandle": "CODE_DIFF"})
    return {"nodes": nodes, "edges": edges}


def test_valid_pipeline_and_order():
    g = validate_graph(pipeline())
    assert g.order.index("merge") > g.order.index("a1")
    assert g.order[-1] == "ship"
    assert g.wants_edits("a1") and g.needs_repo


def test_cycle_rejected():
    p = pipeline(with_test=False, require_tests=False)
    p["edges"].append({"source": "merge", "sourceHandle": "CONFLICTS", "target": "a1", "targetHandle": "CONTEXT"})
    with pytest.raises(GraphValidationError) as e:
        validate_graph(p)
    assert "CYCLE_DETECTED" in e.value.errors


def test_socket_mismatch_and_missing_handles():
    p = pipeline(with_test=False, require_tests=False)
    p["edges"].append({"source": "a1", "sourceHandle": "TEXT_RESPONSE", "target": "gate", "targetHandle": "CODE_DIFF"})
    p["edges"].append({"source": "a2", "target": "gate"})
    with pytest.raises(GraphValidationError) as e:
        validate_graph(p)
    assert any(x.startswith("SOCKET_MISMATCH:a1.TEXT_RESPONSE") for x in e.value.errors)
    assert any(x.startswith("SOCKET_MISMATCH:a2.None") for x in e.value.errors)


def test_delivery_must_take_diff_from_its_gate():
    p = pipeline(with_test=False, require_tests=False)
    p["edges"] = [e for e in p["edges"] if not (e["target"] == "ship" and e["targetHandle"] == "CODE_DIFF")]
    p["edges"].append({"source": "merge", "sourceHandle": "CODE_DIFF", "target": "ship", "targetHandle": "CODE_DIFF"})
    with pytest.raises(GraphValidationError) as e:
        validate_graph(p)
    assert "DELIVERY_DIFF_NOT_FROM_ITS_APPROVAL_GATE:ship" in e.value.errors


def test_delivery_requires_tests_by_default():
    with pytest.raises(GraphValidationError) as e:
        validate_graph(pipeline(with_test=False, require_tests=True))
    assert "DELIVERY_REQUIRES_TEST_RESULT:ship" in e.value.errors


def test_gate_cannot_be_bypassed_or_muted():
    p = pipeline()
    p["nodes"][3]["data"] = {"bypassed": True}
    with pytest.raises(GraphValidationError) as e:
        validate_graph(p)
    assert "CANNOT_BYPASS:gate" in e.value.errors


def test_bad_node_data_and_ids():
    p = pipeline()
    p["nodes"][0]["data"] = {"prompt": ""}
    p["nodes"][1]["id"] = "__start__"
    with pytest.raises(GraphValidationError) as e:
        validate_graph(p)
    assert any("BAD_NODE_DATA:a1" in x for x in e.value.errors)
    assert any("BAD_NODE_ID" in x for x in e.value.errors)


def test_cost_estimate_flags_unpriced_paid_models(settings):
    reg = Registry(settings.providers_file)
    p = pipeline()
    p["nodes"][0]["data"]["provider"] = "anthropic"
    est, unpriced = estimate_run_cost(validate_graph(p), reg)
    assert unpriced == ["anthropic/m"] and est == 0.0
    d = policy.evaluate("workflow_queue", {"estimated_cost_usd": est, "max_cost_usd": 5, "unpriced_models": unpriced})
    assert not d.allow


# ---------- policy ----------
def test_doctor_policy_selftest(settings):
    assert doctor._policy_selftest(settings.sandbox_root) == []


def test_delivery_policy():
    ok = {"branch": "agentcanvas/abc", "branch_prefix": "agentcanvas/", "protected_branches": ["main"],
          "diff_sha256": "b" * 64, "approval": {"approved": True, "diff_sha256": "b" * 64},
          "tests": {"passed": True, "diff_sha256": "b" * 64}, "require_tests": True, "mode": "local_branch"}
    assert policy.evaluate("delivery", ok).allow
    assert not policy.evaluate("delivery", {**ok, "branch": "main"}).allow
    assert not policy.evaluate("delivery", {**ok, "branch": "agentcanvas/main"}).allow
    assert not policy.evaluate("delivery", {**ok, "approval": {"approved": True, "diff_sha256": "c" * 64}}).allow
    assert not policy.evaluate("delivery", {**ok, "tests": {"passed": False, "diff_sha256": "b" * 64}}).allow


# ---------- edits ----------
def test_edits_preserve_crlf_and_require_unique_match(repo):
    plan = parse_plan('<think>hmm</think>```json\n{"summary":"s","edits":[{"op":"replace","path":"win.txt",'
                      '"search":"line two\\n","replace":"line 2\\n"}]}\n```')
    apply_plan(repo, plan)
    assert (repo / "win.txt").read_bytes() == b"line one\r\nline 2\r\n"
    with pytest.raises(EditError, match="matched 2 times"):
        apply_plan(repo, parse_plan({"edits": [{"op": "replace", "path": "app.py", "search": "    return a",
                                                "replace": "x"}]}))


@pytest.mark.parametrize("path", ["../x.py", "/etc/passwd", ".git/config", "sub/../../x", ".env", "keys/id.pem", "C:/x"])
def test_edits_block_dangerous_paths(repo, path):
    with pytest.raises(EditError):
        apply_plan(repo, parse_plan({"edits": [{"op": "create", "path": path, "content": "x"}]}))


def test_create_existing_requires_replace(repo):
    with pytest.raises(EditError, match="already exists"):
        apply_plan(repo, parse_plan({"edits": [{"op": "create", "path": "app.py", "content": ""}]}))


# ---------- proc ----------
async def test_proc_timeout_kills_tree():
    t = time.time()
    with pytest.raises(TimeoutError):
        await run_proc([sys.executable, "-c", "import subprocess,sys,time;"
                        "subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);time.sleep(60)"],
                       timeout=1)
    assert time.time() - t < 15


async def test_proc_cancellation_kills_child():
    task = asyncio.create_task(run_proc([sys.executable, "-c", "import time;time.sleep(60)"], timeout=120))
    await asyncio.sleep(0.5)
    task.cancel()
    t = time.time()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.time() - t < 10


async def test_proc_output_cap():
    code, out, _ = await run_proc([sys.executable, "-c", "print('x'*5_000_000)"], max_out=1000)
    assert code == 0 and len(out) == 1000


# ---------- rate limiter ----------
async def test_aimd_trips_breaker_after_congestion():
    c = AIMDController(initial=4, maximum=8, trip_after=3, cooldown=60)
    for _ in range(3):
        await c.acquire()
        await c.release("congestion")
    assert c.limit == 1
    with pytest.raises(CircuitOpenError):
        await c.acquire()


# ---------- redaction & risk ----------
def test_redaction_live_and_patterns():
    r = SecretRedactor()
    r.register("my-very-secret-token-123")
    out = r.redact("a my-very-secret-token-123 b sk-ant-abcdefghijklmnopqrstu ghp_abcdefghijklmnopqrstuvwxyz12")
    assert "secret-token" not in out and "sk-ant" not in out and "ghp_" not in out


def test_risk_flags():
    d = ("diff --git a/apps/web/package.json b/apps/web/package.json\n+++ b/apps/web/package.json\n"
         "+  \"x\": 1\ndiff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n"
         "+key = 'sk-abcdefghijklmnopqrstuv'\n")
    flags = " | ".join(scan_risk_flags(d))
    assert "Dependency manifest" in flags and "CI/CD" in flags and "secret" in flags
