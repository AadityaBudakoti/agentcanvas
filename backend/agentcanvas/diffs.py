"""Diff risk scanning and fail-closed 3-way merge.

v0 ran `git apply --check` on diffs that git itself had just generated from the same base,
which can never fail. v1 drops that and instead (a) triggers repair on the failures that do
happen (bad JSON, non-unique search, empty diff), and (b) surfaces risk flags at the gate.
"""
from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

from .redact import find_secrets
from .repo import apply_patch, clone_at, staged_diff

FILE_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$", re.MULTILINE)
RISK_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(^|/)\.github/workflows/"), "CI/CD workflow changed"),
    (re.compile(r"(^|/)\.env(\.|$)"), "Environment file changed"),
    (re.compile(r"(^|/)(package\.json|package-lock\.json|pnpm-lock\.yaml|yarn\.lock|requirements[^/]*\.txt|"
                r"pyproject\.toml|poetry\.lock|uv\.lock|go\.mod|Cargo\.toml|pom\.xml|build\.gradle(\.kts)?)$"),
     "Dependency manifest or lockfile changed"),
    (re.compile(r"(^|/)(Dockerfile|docker-compose[^/]*\.ya?ml)$"), "Container build file changed"),
    (re.compile(r"(^|/)(setup\.py|conftest\.py|Makefile|\.pre-commit-config\.yaml)$"),
     "File that executes during setup/tests changed"),
]


def changed_files(diff_text: str) -> list[str]:
    return sorted({m.group(2) for m in FILE_RE.finditer(diff_text)})


def scan_risk_flags(diff_text: str) -> list[str]:
    flags: list[str] = []
    files = changed_files(diff_text)
    for pat, label in RISK_RULES:
        hits = [f for f in files if pat.search(f)]
        if hits:
            flags.append(f"{label}: {', '.join(hits[:5])}")
    if re.search(r"^new file mode 120000|^new mode 120000", diff_text, re.MULTILINE):
        flags.append("Symlink introduced")
    if "GIT binary patch" in diff_text:
        flags.append("Binary file changed")
    added = "\n".join(l[1:] for l in diff_text.splitlines() if l.startswith("+") and not l.startswith("+++"))
    if find_secrets(added):
        flags.append("Added lines look like a secret/credential")
    deleted = len(re.findall(r"^deleted file mode", diff_text, re.MULTILINE))
    if deleted >= 5:
        flags.append(f"{deleted} files deleted")
    return flags


async def three_way_merge(repo: Path, base_sha: str, diffs: list[str], scratch_root: Path,
                          run_id: str | None = None) -> tuple[str, list[dict]]:
    """Merge sibling diffs (all against base_sha). Any conflict -> ("", conflicts)."""
    non_empty = [d for d in diffs if d.strip()]
    if not non_empty:
        return "", []
    if len(non_empty) == 1:
        return non_empty[0], []
    tmp = Path(tempfile.mkdtemp(prefix="merge_", dir=scratch_root))
    try:
        ws = tmp / "repo"
        await clone_at(repo, base_sha, ws, run_id=run_id)
        conflicts = []
        for idx, d in enumerate(non_empty):
            ok, err = await apply_patch(ws, d, three_way=True)
            if not ok:
                conflicts.append({"branch_index": idx, "files": changed_files(d), "error": err[:800]})
        if conflicts:
            return "", conflicts
        return await staged_diff(ws, base_sha, run_id=run_id), []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
