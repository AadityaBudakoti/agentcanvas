"""MCP endpoint (Streamable HTTP at /mcp/) so IDE agents can list and start saved workflows.

Deliberately NOT exposed over MCP: approving, recovering, halting. An agent calling this
server can never approve its own change; approval is a human action in the UI only.
Sandboxed agents have no network, so the v0 recursion/trace-token machinery is unnecessary
(and v0's version could be bypassed by omitting the header).
Uses `MCPServer` (mcp >= 2; v0 imported `FastMCP`, which mcp 2.x removed).
"""
from __future__ import annotations

import json

from mcp.server.mcpserver import MCPServer

from .runs import RunService


def build_mcp(runs: RunService) -> MCPServer:
    mcp = MCPServer("AgentCanvas", instructions=(
        "Start saved AgentCanvas workflows and check their status. Changes are delivered only "
        "after a human approves them in the AgentCanvas UI."))

    @mcp.tool()
    async def list_workflows() -> str:
        """List saved workflows (name, repo path, last update)."""
        rows = await runs.svc.store.list_workflows()
        return json.dumps(rows, default=str)

    @mcp.tool()
    async def start_workflow(workflow_name: str, goal: str) -> str:
        """Start a saved workflow on its saved repository. Returns the run id."""
        wf = await runs.svc.store.get_workflow(workflow_name)
        if not wf:
            return json.dumps({"error": f"No saved workflow named '{workflow_name}'."})
        try:
            res = await runs.start(graph_payload=wf["definition"], goal=goal[:4000],
                                   repo_path=wf["repo_path"], workflow_name=workflow_name,
                                   source="mcp", actor="mcp")
        except Exception as exc:
            return json.dumps({"error": str(exc)})
        return json.dumps({**res, "note": "Approve the change in the AgentCanvas UI."})

    @mcp.tool()
    async def get_run(run_id: str) -> str:
        """Get a run's status, spend and failure reason."""
        try:
            row = await runs.svc.store.get_run(run_id)
        except Exception:
            row = None
        if not row:
            return json.dumps({"error": "Run not found."})
        keep = ("id", "workflow_name", "status", "spent_cost_usd", "estimated_cost_usd", "failure_reason",
                "started_at", "completed_at")
        return json.dumps({k: row[k] for k in keep}, default=str)

    return mcp
