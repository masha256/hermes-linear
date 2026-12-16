"""The chat-context block (RET-309 spec §5): what a Linear chat has attached.

Pure: stable entry keys, the selection of entries not shown yet, and the
rendered block. The reads (``LinearClient.session_context`` / ``issues_brief`` /
``projects_brief``) and the marking live in ``turns.TurnEngine._hand_off``.
"""

from __future__ import annotations

import hashlib
import json

from .constants import CHAT_CONTEXT_MAX_NEW, CHAT_CONTEXT_RAW_CAP

HEADER = "Chat context (attached in Linear):"


def _canonical(entry: object) -> str:
    return json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)


def _ref(entry: object, kind: str) -> str | None:
    """The id of ``entry`` when it references a ``kind`` (``issue`` / ``project``)."""
    if not isinstance(entry, dict):
        return None
    ref = entry.get(f"{kind}Id")
    if not ref and entry.get("type") == kind:
        ref = entry.get("id")
    return str(ref) if ref else None


def entry_key(entry: object) -> str:
    """``issue:<id>``, ``project:<id>``, else ``raw:<sha1 of the canonical JSON, 12 hex>``."""
    for kind in ("issue", "project"):
        ref = _ref(entry, kind)
        if ref:
            return f"{kind}:{ref}"
    return "raw:" + hashlib.sha1(_canonical(entry).encode()).hexdigest()[:12]


def select_new(context: object, shown: set[str],
               limit: int = CHAT_CONTEXT_MAX_NEW) -> tuple[list[tuple[str, object]], int]:
    """The ``(key, entry)`` pairs not in ``shown``, in ``context`` order, at most ``limit``;
    plus how many new ones were left over. A non-list ``context`` counts as empty."""
    if not isinstance(context, list):
        return [], 0
    new: list[tuple[str, object]] = []
    seen = set(shown)
    for entry in context:
        key = entry_key(entry)
        if key not in seen:
            seen.add(key)
            new.append((key, entry))
    return new[:limit], max(0, len(new) - limit)


def ids_of(new: list[tuple[str, object]], kind: str) -> list[str]:
    """The ``kind`` (``issue`` / ``project``) ids among ``new``'s keys, in order."""
    prefix = f"{kind}:"
    return [key[len(prefix):] for key, _ in new if key.startswith(prefix)]


def _line(key: str, entry: object, issues: dict[str, dict], projects: dict[str, dict]) -> str:
    kind, _, ref = key.partition(":")
    if kind == "issue":
        i = issues.get(ref)
        if not i:
            return f"- Issue {ref} (not readable)"
        parts = [i.get("identifier") or ref, i.get("title"), i.get("state"), i.get("url")]
        return "- Issue " + " · ".join(p for p in parts if p)
    if kind == "project":
        p = projects.get(ref)
        if not p:
            return f"- Project {ref} (not readable)"
        parts = [p.get("name") or ref, p.get("status"), p.get("url")]
        return "- Project " + " · ".join(x for x in parts if x)
    raw = _canonical(entry)
    if len(raw) > CHAT_CONTEXT_RAW_CAP:
        raw = raw[:CHAT_CONTEXT_RAW_CAP] + "…"
    return f"- Other: {raw}"


def render(new: list[tuple[str, object]], issues: dict[str, dict],
           projects: dict[str, dict], more: int) -> str:
    """The block above the user's message (spec §5.5); ``""`` when nothing is new."""
    if not new:
        return ""
    lines = [HEADER, *(_line(key, entry, issues, projects) for key, entry in new)]
    if more:
        lines.append(f"({more} more not shown)")
    return "\n".join(lines)
