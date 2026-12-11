# AgentCanvas

A visual, policy-gated pipeline for AI code changes: wire **agents → merge → tests → human approval → delivery** on a canvas, and get CI-style guarantees: pinned base commits, fail-closed merges, network-off test sandbox, SHA-bound approvals, exactly-once delivery, crash recovery.

* Local-first: Ollama by default ($0, offline); Anthropic and Gemini APIs optional.
* Windows-first, also Linux/macOS.
* Full design, decisions and runbooks: [`docs/SPEC.md`](docs/SPEC.md).

```powershell
copy .env.example .env; docker compose up -d postgres
cd backend; pip install -e ".[dev]"; agentcanvas doctor; agentcanvas serve
cd ../frontend; npm install; npm run dev
```

License: MIT
