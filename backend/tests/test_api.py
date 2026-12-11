"""HTTP layer: auth, origin checks, workflows, SSE replay, decision, MCP auth."""
import asyncio
import dataclasses
import json
import os
import sys
import threading
import time

import httpx
import pytest
import uvicorn

from agentcanvas.api import create_app
from tests.test_e2e import fake_generate, graph

DSN = os.getenv("AGENTCANVAS_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTCANVAS_TEST_DSN not set")


class LiveServer:
    """Real uvicorn in a thread: Starlette's TestClient buffers whole responses, so it cannot test SSE."""

    def __init__(self, app, port):
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, loop="none", log_level="warning"))
        self.thread = threading.Thread(target=lambda: asyncio.run(
            self.server.serve(), loop_factory=asyncio.SelectorEventLoop if sys.platform == "win32" else None), daemon=True)

    def __enter__(self):
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                return self
            time.sleep(0.05)
        raise RuntimeError("server did not start")

    def __exit__(self, *a):
        self.server.should_exit = True
        self.thread.join(timeout=30)


def read_sse_until(client, url, headers, stop):
    events = []
    with client.stream("GET", url, headers=headers) as r:
        assert r.status_code == 200
        for line in r.iter_lines():
            if line.startswith("data:"):
                ev = json.loads(line[5:])
                events.append(ev)
                if stop(ev):
                    break
    return events


def test_api_end_to_end(settings, repo, monkeypatch):
    monkeypatch.setenv("AGENTCANVAS_OPERATOR_TOKEN", "test-operator-token-123")
    settings = dataclasses.replace(settings, port=8765)
    app = create_app(settings, generate_fn=fake_generate)
    H = {"Authorization": "Bearer test-operator-token-123"}
    with LiveServer(app, 8765), httpx.Client(base_url="http://127.0.0.1:8765", timeout=30) as c:
        assert c.get("/api/health").json()["status"] == "ok"
        assert c.get("/api/schema").status_code == 401
        assert c.get("/api/schema", headers={**H, "Origin": "http://evil.example"}).status_code == 403
        assert "deliveryNode" in c.get("/api/schema", headers=H).json()["sockets"]

        bad = c.put("/api/workflows/bad", headers=H, json={"graph": {"nodes": [], "edges": []}})
        assert bad.status_code == 422
        assert c.put("/api/workflows/demo", headers=H, json={"graph": graph(), "repo_path": str(repo)}).status_code == 200

        rid = c.post("/api/runs", headers=H, json={"workflow_name": "demo", "goal": "g"}).json()["run_id"]
        evs = read_sse_until(c, f"/api/runs/{rid}/events", H,
                             lambda e: e.get("type") == "run" and e.get("status") == "awaiting_approval")
        gate = [e for e in evs if e.get("type") == "node" and e.get("status") == "awaiting_approval"][-1]
        last_seq = evs[-1]["seq"]
        assert c.get(f"/api/artifacts/{gate['diff_sha256']}", headers=H).status_code == 200

        r = c.post(f"/api/runs/{rid}/decision", headers=H,
                   json={"node_id": "gate", "diff_sha256": gate["diff_sha256"], "approved": True})
        assert r.status_code == 200
        # Reconnect with Last-Event-ID: only newer events are replayed, stream ends on terminal event.
        more = read_sse_until(c, f"/api/runs/{rid}/events", {**H, "Last-Event-ID": str(last_seq)},
                              lambda e: e.get("type") == "run" and e.get("terminal"))
        assert more[0]["seq"] == last_seq + 1 and more[-1]["status"] == "completed"
        again = c.post(f"/api/runs/{rid}/decision", headers=H,
                       json={"node_id": "gate", "diff_sha256": gate["diff_sha256"], "approved": True})
        assert again.status_code == 409

        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
        mh = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        assert c.post("/mcp/", json=init, headers=mh).status_code == 401
        ok = c.post("/mcp/", json=init, headers={**mh, "Authorization": H["Authorization"]})
        assert ok.status_code == 200, ok.text
