# Contributing to AgentCanvas

Thanks for your interest! AgentCanvas is a small open-source project, so issues and pull requests are both welcome.

## Before you start

* Read [`docs/SPEC.md`](docs/SPEC.md). It records the design decisions and the safety guarantees (pinned base commits, fail-closed merges, network-off sandbox, SHA-bound approvals, exactly-once delivery). Changes that weaken one of these need a strong reason and a note in the spec.
* For anything larger than a bug fix, open an issue first so we can agree on the approach.

## Dev setup

Follow the Quick start in the [README](README.md). On Windows, `scripts/windows-check.ps1` sets up and verifies everything.

## Making a change

1. Branch from `main`.
2. Keep pull requests focused: one fix or feature each.
3. Backend: add or update tests in `backend/tests/` and run `pytest` from `backend/`.
4. Frontend: run `npm run typecheck` from `frontend/`.
5. Test on Windows where you can; it is the main target.

## Ground rules

* Never commit `.env`, API keys or operator tokens. Use `agentcanvas set-key` for provider keys.
* Keep `AGENTCANVAS_DRY_RUN=true` while developing delivery code so nothing is pushed for real.
* Write clear commit messages that say what changed and why.

By contributing, you agree that your work is released under the [MIT License](LICENSE).
