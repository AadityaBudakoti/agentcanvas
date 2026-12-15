# AgentCanvas

A visual, policy-gated pipeline for AI code changes: wire **agents → merge → tests → human approval → delivery** on a canvas, and get CI-style guarantees: pinned base commits, fail-closed merges, network-off test sandbox, SHA-bound approvals, exactly-once delivery, crash recovery.

* Local-first: Ollama by default ($0, offline); Anthropic and Gemini APIs optional.
* Windows-first, also Linux/macOS.
* Full design, decisions and runbooks: [`docs/SPEC.md`](docs/SPEC.md).

## Prerequisites

* Python 3.12+
* Node.js 20+ (for the Vite + React frontend)
* Docker (Postgres 16, test sandbox, optional Ollama)
* Git

## Quick start

```powershell
copy .env.example .env; docker compose up -d postgres
cd backend; pip install -e ".[dev]"; agentcanvas doctor; agentcanvas serve
cd ../frontend; npm install; npm run dev
```

On Windows, `scripts/windows-check.ps1` sets up and verifies everything in one go (safe to re-run; logs to `scripts/check-log.txt`).

## CLI

| Command | What it does |
|---|---|
| `agentcanvas serve` | Start the API server |
| `agentcanvas doctor` | Check environment, DB and providers; migrates a fresh DB |
| `agentcanvas migrate` | Apply database migrations |
| `agentcanvas set-key <provider>` | Store an API key in the OS keychain |
| `agentcanvas token` | Show the local operator token |

## Layout

```
backend/    FastAPI engine, policy, sandbox, delivery (+ tests/)
frontend/   React Flow canvas (Vite + TypeScript)
config/     providers.yaml (model/provider settings)
docs/       SPEC.md (design, decisions, runbooks)
scripts/    Windows setup/verification
```

## Tests

```powershell
cd backend; pytest
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT
