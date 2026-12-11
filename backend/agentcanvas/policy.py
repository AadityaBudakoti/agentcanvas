"""In-process, default-deny policy engine.

v1 replaces the external OPA container with pure, unit-tested Python rules:
* Fail-closed is structural: unknown action -> deny; any exception inside a rule -> deny.
* No network hop, no "OPA unreachable" mode, no dev-mode fallback that silently allows.
* Path rules use commonpath containment (v0's Rego `startswith` let `/tmp/sandbox-evil`
  through when the root was `/tmp/sandbox`).
The rules are written as small functions over plain dicts so they port 1:1 to Rego later.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Callable

from .repo import path_within

log = logging.getLogger("agentcanvas.policy")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,120}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class PolicyDenied(PermissionError):
    pass


@dataclass
class Decision:
    allow: bool
    reasons: list[str] = field(default_factory=list)


def _workflow_queue(i: dict) -> list[str]:
    out = []
    cost = i.get("estimated_cost_usd")
    if not isinstance(cost, (int, float)) or cost < 0:
        out.append("Missing or invalid cost estimate.")
    elif cost > i["max_cost_usd"]:
        out.append(f"Estimated worst-case cost ${cost:.2f} exceeds the ${i['max_cost_usd']:.2f} cap.")
    if i.get("unpriced_models"):
        out.append("No price configured for: " + ", ".join(sorted(i["unpriced_models"]))
                   + " (add it to config/providers.yaml).")
    return out


def _model_call(i: dict) -> list[str]:
    projected = i["spent_usd"] + i["worst_case_call_usd"]
    if projected > i["max_cost_usd"]:
        return [f"Call would raise spend to ${projected:.2f}, above the ${i['max_cost_usd']:.2f} cap."]
    return []


def _repo_access(i: dict) -> list[str]:
    if not any(path_within(i["repo_path"], r) for r in i["allowed_roots"]):
        return [f"Repository '{i['repo_path']}' is outside ALLOWED_REPO_ROOTS."]
    return []


def _sandbox_run(i: dict) -> list[str]:
    out = []
    if i["image"] not in i["image_allowlist"]:
        out.append(f"Image '{i['image']}' is not in SANDBOX_IMAGE_ALLOWLIST.")
    if i["network"] not in ("none", "bridge"):
        out.append(f"Network mode '{i['network']}' is not allowed.")
    if i["network"] != "none" and i["phase"] != "setup":
        out.append("Only the setup phase (trusted base code) may use the network.")
    for m in i["mounts"]:
        if not path_within(m, i["sandbox_root"]):
            out.append(f"Mount '{m}' is outside the sandbox root.")
    return out


def _delivery(i: dict) -> list[str]:
    out = []
    branch = i["branch"]
    if not BRANCH_RE.match(branch) or ".." in branch or branch.endswith((".lock", "/")):
        out.append(f"Invalid branch name '{branch}'.")
    if not branch.startswith(i["branch_prefix"]):
        out.append(f"Branch must start with '{i['branch_prefix']}'.")
    if branch.split("/")[-1] in i["protected_branches"] or branch in i["protected_branches"]:
        out.append(f"Branch '{branch}' is protected.")
    diff_sha = i["diff_sha256"]
    if not SHA256_RE.match(diff_sha or ""):
        out.append("Delivery has no valid diff SHA.")
    ap = i.get("approval") or {}
    if not (ap.get("approved") is True and ap.get("diff_sha256") == diff_sha):
        out.append("Delivery requires an approval bound to this exact diff.")
    if i.get("require_tests"):
        tr = i.get("tests") or {}
        if not (tr.get("passed") is True and tr.get("diff_sha256") == diff_sha):
            out.append("Delivery requires passing tests on this exact diff.")
    if i["mode"] not in ("local_branch", "github_pr"):
        out.append(f"Unknown delivery mode '{i['mode']}'.")
    return out


RULES: dict[str, Callable[[dict], list[str]]] = {
    "workflow_queue": _workflow_queue,
    "model_call": _model_call,
    "repo_access": _repo_access,
    "sandbox_run": _sandbox_run,
    "delivery": _delivery,
}


def evaluate(action: str, data: dict) -> Decision:
    rule = RULES.get(action)
    if rule is None:
        return Decision(False, [f"Unknown action '{action}' (default deny)."])
    try:
        reasons = rule(data)
    except Exception as exc:  # malformed input must never allow
        log.warning("policy rule %s errored: %r", action, exc)
        return Decision(False, [f"Policy input invalid for '{action}' (default deny)."])
    return Decision(not reasons, reasons)


def enforce(action: str, data: dict) -> None:
    d = evaluate(action, data)
    if not d.allow:
        raise PolicyDenied("; ".join(d.reasons))
