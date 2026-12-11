"""Graph model, socket matrix, validation and worst-case cost estimation.

The socket matrix is the single source of truth: the frontend fetches it from
GET /api/schema instead of keeping a hand-copied twin (v0 duplicated it in TSX).

Key v1 invariants enforced here (all were gaps in v0):
* Handles are explicit; no silent TEXT_RESPONSE->CONTEXT defaults.
* Per-socket input cardinality (e.g. an approval gate takes exactly one diff).
* A delivery's CODE_DIFF and APPROVAL must come from the SAME approval gate, so the
  delivered diff is provably the approved diff.
* If a delivery requires tests, its TEST_RESULT must come from a testNode upstream of
  that gate.
* Only agent nodes may be bypassed; gates and tests can never be muted or bypassed.
"""
from __future__ import annotations

import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .backends import estimate_tokens
from .providers import Registry

NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore")
    label: str = ""


class AgentData(_Base):
    provider: str = "ollama"
    model: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=20_000)
    contextGlobs: list[str] = Field(default_factory=list, max_length=50)
    contextTokens: int = Field(default=16_000, ge=0, le=400_000)
    maxOutputTokens: int = Field(default=4096, ge=256, le=64_000)
    numCtx: int = Field(default=32_768, ge=2048, le=262_144)
    timeoutSec: int = Field(default=300, ge=30, le=1800)
    muted: bool = False
    bypassed: bool = False


class MergeData(_Base):
    pass


class SandboxTestData(_Base):
    image: str = "python:3.12-slim"
    setupCommand: str | None = Field(default=None, max_length=2000)
    testCommand: str = Field(min_length=1, max_length=2000)
    timeoutSec: int = Field(default=600, ge=30, le=3600)
    cpus: str = "2"
    memory: str = "2g"


class ApprovalData(_Base):
    pass


class DeliveryData(_Base):
    mode: Literal["local_branch", "github_pr"] = "local_branch"
    branchName: str | None = Field(default=None, max_length=120)
    requireTests: bool = True
    prTitle: str = Field(default="AgentCanvas change", max_length=200)
    muted: bool = False


DATA_MODELS: dict[str, type[_Base]] = {
    "agentNode": AgentData,
    "mergeNode": MergeData,
    "testNode": SandboxTestData,
    "approvalGate": ApprovalData,
    "deliveryNode": DeliveryData,
}

# socket -> (type, min_inputs, max_inputs)  (max None = unbounded)
SOCKETS: dict[str, dict[str, dict[str, Any]]] = {
    "agentNode": {
        "in": {"CONTEXT": ("TEXT", 0, None), "TASK_SPEC": ("TEXT", 0, None), "CODE_DIFF": ("DIFF", 0, 1)},
        "out": {"TEXT_RESPONSE": "TEXT", "CODE_DIFF": "DIFF"},
    },
    "mergeNode": {
        "in": {"CODE_DIFF": ("DIFF", 1, None)},
        "out": {"CODE_DIFF": "DIFF", "CONFLICTS": "TEXT"},
    },
    "testNode": {
        "in": {"CODE_DIFF": ("DIFF", 1, 1)},
        "out": {"CODE_DIFF": "DIFF", "TEST_RESULT": "TEST_RESULT", "TEST_LOG": "TEXT"},
    },
    "approvalGate": {
        "in": {"CODE_DIFF": ("DIFF", 1, 1), "TEST_RESULT": ("TEST_RESULT", 0, 1)},
        "out": {"CODE_DIFF": "DIFF", "APPROVAL": "APPROVAL"},
    },
    "deliveryNode": {
        "in": {"CODE_DIFF": ("DIFF", 1, 1), "APPROVAL": ("APPROVAL", 1, 1), "TEST_RESULT": ("TEST_RESULT", 0, 1)},
        "out": {},
    },
}


def schema_for_frontend() -> dict:
    return {
        t: {
            "in": {k: {"type": v[0], "min": v[1], "max": v[2]} for k, v in s["in"].items()},
            "out": dict(s["out"]),
        }
        for t, s in SOCKETS.items()
    }


class GraphValidationError(ValueError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass
class Edge:
    source: str
    target: str
    sourceHandle: str
    targetHandle: str


@dataclass
class NodeDef:
    id: str
    type: str
    data: Any


@dataclass
class ValidatedGraph:
    nodes: dict[str, NodeDef]
    edges: list[Edge]
    incoming: dict[str, list[Edge]] = field(default_factory=dict)
    outgoing: dict[str, list[Edge]] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)

    @property
    def needs_repo(self) -> bool:
        return any(n.type != "agentNode" for n in self.nodes.values()) or any(
            e.sourceHandle == "CODE_DIFF" for e in self.edges
        )

    def wants_edits(self, node_id: str) -> bool:
        return any(e.sourceHandle == "CODE_DIFF" for e in self.outgoing[node_id])

    def ancestors(self, node_id: str) -> set[str]:
        seen, stack = set(), [node_id]
        while stack:
            for e in self.incoming[stack.pop()]:
                if e.source not in seen:
                    seen.add(e.source)
                    stack.append(e.source)
        return seen


def validate_graph(payload: dict, max_nodes: int = 64, max_edges: int = 256) -> ValidatedGraph:
    errors: list[str] = []
    raw_nodes = payload.get("nodes") or []
    raw_edges = payload.get("edges") or []
    if not raw_nodes:
        raise GraphValidationError(["EMPTY_GRAPH"])
    if len(raw_nodes) > max_nodes or len(raw_edges) > max_edges:
        raise GraphValidationError(["GRAPH_TOO_LARGE"])

    nodes: dict[str, NodeDef] = {}
    for n in raw_nodes:
        nid, ntype = n.get("id"), n.get("type")
        if not isinstance(nid, str) or not NODE_ID_RE.match(nid):
            errors.append(f"BAD_NODE_ID:{nid!r}")
            continue
        if nid in nodes:
            errors.append(f"DUPLICATE_NODE_ID:{nid}")
            continue
        if ntype not in DATA_MODELS:
            errors.append(f"UNKNOWN_NODE_TYPE:{nid}:{ntype}")
            continue
        try:
            data = DATA_MODELS[ntype].model_validate(n.get("data") or {})
        except ValidationError as exc:
            for e in exc.errors()[:5]:
                errors.append(f"BAD_NODE_DATA:{nid}.{'.'.join(map(str, e['loc']))}:{e['msg']}")
            continue
        nodes[nid] = NodeDef(nid, ntype, data)

    edges: list[Edge] = []
    seen_edges: set[tuple] = set()
    for e in raw_edges:
        src, tgt, sh, th = e.get("source"), e.get("target"), e.get("sourceHandle"), e.get("targetHandle")
        if src not in nodes or tgt not in nodes:
            errors.append(f"DANGLING_EDGE:{src}->{tgt}")
            continue
        if src == tgt:
            errors.append(f"SELF_LOOP:{src}")
            continue
        out_t = SOCKETS[nodes[src].type]["out"].get(sh)
        in_spec = SOCKETS[nodes[tgt].type]["in"].get(th)
        if out_t is None or in_spec is None or out_t != in_spec[0]:
            errors.append(f"SOCKET_MISMATCH:{src}.{sh}->{tgt}.{th}")
            continue
        key = (src, tgt, sh, th)
        if key in seen_edges:
            errors.append(f"DUPLICATE_EDGE:{src}.{sh}->{tgt}.{th}")
            continue
        seen_edges.add(key)
        edges.append(Edge(src, tgt, sh, th))

    if errors:
        raise GraphValidationError(errors)

    g = ValidatedGraph(nodes, edges, {k: [] for k in nodes}, {k: [] for k in nodes})
    for e in edges:
        g.incoming[e.target].append(e)
        g.outgoing[e.source].append(e)

    # Input cardinality
    for nid, n in nodes.items():
        counts: dict[str, int] = defaultdict(int)
        for e in g.incoming[nid]:
            counts[e.targetHandle] += 1
        for sock, (_, lo, hi) in SOCKETS[n.type]["in"].items():
            c = counts[sock]
            if c < lo:
                errors.append(f"MISSING_INPUT:{nid}.{sock}")
            if hi is not None and c > hi:
                errors.append(f"TOO_MANY_INPUTS:{nid}.{sock}({c}>{hi})")

    # Mute/bypass rules (checked on the RAW data: models ignore unknown keys, so a
    # `bypassed: true` on a gate must be rejected here, never silently dropped)
    raw_data = {n.get("id"): (n.get("data") or {}) for n in raw_nodes}
    for nid, n in nodes.items():
        if n.type not in ("agentNode", "deliveryNode") and raw_data[nid].get("muted"):
            errors.append(f"CANNOT_MUTE:{nid}")
        if n.type != "agentNode" and raw_data[nid].get("bypassed"):
            errors.append(f"CANNOT_BYPASS:{nid}")

    # Cycle check + topological order (Kahn)
    indeg = {nid: 0 for nid in nodes}
    succ: dict[str, set[str]] = defaultdict(set)
    for e in edges:
        if e.target not in succ[e.source]:
            succ[e.source].add(e.target)
            indeg[e.target] += 1
    q = deque(sorted(nid for nid, d in indeg.items() if d == 0))
    order = []
    while q:
        cur = q.popleft()
        order.append(cur)
        for nxt in sorted(succ[cur]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                q.append(nxt)
    if len(order) != len(nodes):
        errors.append("CYCLE_DETECTED")
    g.order = order

    # Delivery provenance
    if "CYCLE_DETECTED" not in errors:
        for nid, n in nodes.items():
            if n.type != "deliveryNode":
                continue
            by_sock = {e.targetHandle: e for e in g.incoming[nid]}
            d, a = by_sock.get("CODE_DIFF"), by_sock.get("APPROVAL")
            if d and a and (nodes[d.source].type != "approvalGate" or d.source != a.source):
                errors.append(f"DELIVERY_DIFF_NOT_FROM_ITS_APPROVAL_GATE:{nid}")
            if n.data.requireTests:
                t = by_sock.get("TEST_RESULT")
                if not t:
                    errors.append(f"DELIVERY_REQUIRES_TEST_RESULT:{nid}")
                elif a and t.source not in g.ancestors(a.source):
                    errors.append(f"TEST_NOT_UPSTREAM_OF_GATE:{nid}")

    if errors:
        raise GraphValidationError(errors)
    return g


UPSTREAM_ALLOWANCE_TOKENS = 4000
REPAIR_ATTEMPTS = 1


def worst_case_node_cost(registry: Registry, data: AgentData) -> float | None:
    price = registry.price(data.provider, data.model)
    if price is None:
        return None
    in_tok = estimate_tokens(data.prompt) + data.contextTokens + UPSTREAM_ALLOWANCE_TOKENS + 600
    out_tok = data.maxOutputTokens
    per_call = (in_tok * price.input + out_tok * price.output) / 1_000_000
    return per_call * (1 + REPAIR_ATTEMPTS)


def estimate_run_cost(g: ValidatedGraph, registry: Registry) -> tuple[float, list[str]]:
    """Upper bound used by the workflow_queue policy. Returns (usd, unpriced 'provider/model')."""
    total, unpriced = 0.0, []
    for n in g.nodes.values():
        if n.type != "agentNode" or n.data.muted or n.data.bypassed:
            continue
        registry.spec(n.data.provider)  # raises on unknown provider
        c = worst_case_node_cost(registry, n.data)
        if c is None:
            unpriced.append(f"{n.data.provider}/{n.data.model}")
        else:
            total += c
    return round(total, 4), unpriced
