"""Structured edit protocol for model-only backends.

Models never get a shell. They return JSON edits that the host applies inside an isolated
throwaway clone; git then produces the diff. Because no model-written code executes here,
this step does not need a container (tests do; see sandbox.py).

Fixes vs v0 draft:
* Line endings are preserved byte-exactly (v0's read_text/write_text converted CRLF files
  to LF on Windows, so every line showed as changed).
* Explicit ops (replace/create/delete); an empty `search` no longer silently overwrites a file.
* `.git/` and secret-looking files can never be written.
"""
from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.DOTALL)
FORBIDDEN_PARTS = {".git"}
MAX_FILE_BYTES = 512_000


class Edit(BaseModel):
    op: Literal["replace", "create", "delete"]
    path: str = Field(min_length=1, max_length=300)
    search: str | None = None
    replace: str | None = None
    content: str | None = None


class EditPlan(BaseModel):
    summary: str = Field(default="", max_length=4000)
    edits: list[Edit] = Field(default_factory=list, max_length=50)


EDIT_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": ["replace", "create", "delete"]},
                    "path": {"type": "string"},
                    "search": {"type": "string"},
                    "replace": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["op", "path"],
            },
        },
    },
    "required": ["summary", "edits"],
}

EDIT_INSTRUCTIONS = (
    "Respond ONLY with JSON matching this shape:\n"
    '{"summary": "<what changed and why>", "edits": [\n'
    '  {"op": "replace", "path": "<repo-relative path>", "search": "<exact existing text, unique in file>", "replace": "<new text>"},\n'
    '  {"op": "create", "path": "<new file>", "content": "<full content>"},\n'
    '  {"op": "delete", "path": "<file>"}\n'
    "]}\n"
    "Rules: `search` must be copied exactly from the file shown and must occur exactly once; "
    "include enough surrounding lines to be unique. Use forward slashes in paths."
)


class EditError(ValueError):
    pass


def parse_plan(raw: str | dict) -> EditPlan:
    if isinstance(raw, dict):
        data = raw
    else:
        text = THINK_RE.sub("", raw).strip()
        text = FENCE_RE.sub("", text).strip()
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            start, end = text.find("{"), text.rfind("}")
            if start < 0 or end <= start:
                raise EditError("Model output is not JSON.") from None
            try:
                data = json.loads(text[start : end + 1])
            except json.JSONDecodeError as exc:
                raise EditError(f"Model output is not valid JSON: {exc}") from None
    try:
        return EditPlan.model_validate(data)
    except ValidationError as exc:
        raise EditError(f"Edit JSON failed validation: {exc.errors()[:3]}") from None


def is_sensitive_path(rel: str) -> bool:
    name = PurePosixPath(rel).name.lower()
    return (
        name == ".env" or name.startswith(".env.")
        or name.endswith((".pem", ".key", ".p12", ".pfx"))
        or name in {"id_rsa", "id_ed25519", ".npmrc", ".pypirc"}
    )


def _safe_target(ws: Path, rel: str) -> Path:
    p = PurePosixPath(rel.replace("\\", "/"))
    if p.is_absolute() or ".." in p.parts or (p.parts and p.parts[0].endswith(":")):
        raise EditError(f"Illegal path '{rel}'.")
    if FORBIDDEN_PARTS & set(p.parts):
        raise EditError(f"Edits inside .git are forbidden: '{rel}'.")
    if is_sensitive_path(rel):
        raise EditError(f"Edits to secret-bearing files are forbidden: '{rel}'.")
    target = (ws / Path(*p.parts)).resolve()
    if ws.resolve() not in target.parents:
        raise EditError(f"Path escapes workspace: '{rel}'.")
    return target


def _match_eol(text: str, eol: str) -> str:
    text = text.replace("\r\n", "\n")
    return text.replace("\n", eol) if eol == "\r\n" else text


def apply_plan(ws: Path, plan: EditPlan) -> list[str]:
    """Apply edits atomically-ish (validate all, then write). Returns touched paths."""
    staged: list[tuple[Path, bytes | None]] = []
    for e in plan.edits:
        target = _safe_target(ws, e.path)
        if e.op == "delete":
            if not target.is_file():
                raise EditError(f"Cannot delete missing file '{e.path}'.")
            staged.append((target, None))
            continue
        if e.op == "create":
            if target.exists():
                raise EditError(f"'{e.path}' already exists; use op=replace.")
            content = (e.content or "").encode("utf-8")
            if len(content) > MAX_FILE_BYTES:
                raise EditError(f"'{e.path}' too large.")
            staged.append((target, content))
            continue
        # replace
        if not target.is_file():
            raise EditError(f"Cannot replace in missing file '{e.path}'.")
        raw = target.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise EditError(f"'{e.path}' is not UTF-8 text.") from None
        eol = "\r\n" if "\r\n" in text else "\n"
        search = _match_eol(e.search or "", eol)
        if not search:
            raise EditError(f"Empty search block for '{e.path}'.")
        n = text.count(search)
        if n != 1:
            raise EditError(f"Search block matched {n} times in '{e.path}' (must be exactly 1).")
        updated = text.replace(search, _match_eol(e.replace or "", eol), 1)
        staged.append((target, updated.encode("utf-8")))

    touched = []
    for target, data in staged:
        if data is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        touched.append(target.relative_to(ws.resolve()).as_posix())
    return touched
