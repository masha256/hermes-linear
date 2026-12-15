"""Workbench session presentation (RET-308): the session title and the superpowers plan.

The builders here are pure: no I/O and no logging. ``build_plan`` takes the dict that
``LinearClient.presentation_snapshot`` returns and the app's Linear user id.
"""

from __future__ import annotations

import re

from .sync import MANAGED_TITLE_RE, SYNC_TITLE_PREFIXES

TITLE_MAX = 255
CONTENT_MAX = 10_000
#: Task entries shown before the ``… N more tasks`` entry; with Design, Spec, Plan, the
#: overflow entry and Pull request the plan stays within Linear's 100 entries.
TASK_ENTRIES_MAX = 95

_WS_RE = re.compile(r"\s+")
_TASK_N_RE = re.compile(r"^T(\d+) ·")
_SPEC_PREFIX, _PLAN_PREFIX = SYNC_TITLE_PREFIXES

_TASK_STATUS = {
    "triage": "pending", "backlog": "pending", "unstarted": "pending",
    "started": "inProgress", "completed": "completed", "canceled": "canceled",
}
_DONE = ("completed", "canceled")


def _markers():
    """``(BLOCKED_LABEL, GITHUB_PR_RE)``, imported lazily: ``agent_tools`` imports the
    adapter, which will import this module."""
    from .agent_tools import BLOCKED_LABEL
    from .tools_attach import GITHUB_PR_RE
    return BLOCKED_LABEL, GITHUB_PR_RE


def session_title(identifier: str, title: str | None) -> str | None:
    """``"<identifier> · <title>"`` with whitespace runs collapsed to one space, cut to
    255 characters (``…`` last when cut). None when the title is empty or blank."""
    if not title or not title.strip():
        return None
    text = _WS_RE.sub(" ", f"{identifier} · {title}").strip()
    if len(text) > TITLE_MAX:
        text = text[:TITLE_MAX - 1] + "…"
    return text


def _entry(content: str, status: str) -> dict:
    return {"content": content[:CONTENT_MAX], "status": status}


def build_plan(snap: dict, app_user_id: str) -> list[dict]:
    """The superpowers session plan (spec §1.4): Design, Spec, Plan, the task tickets
    ordered by ``n``, then Pull request."""
    blocked_label, pr_re = _markers()
    mine = [d.get("title") or "" for d in snap.get("documents") or []
            if d.get("creator_id") == app_user_id]
    has_spec = any(t.startswith(_SPEC_PREFIX) for t in mine)
    has_plan = any(t.startswith(_PLAN_PREFIX) for t in mine)

    tasks = []
    for c in snap.get("children") or []:
        title = c.get("title") or ""
        m = _TASK_N_RE.match(title)
        if m is None or not MANAGED_TITLE_RE.match(title):
            continue
        tasks.append((int(m.group(1)), title, c.get("state_type"), c.get("labels") or []))
    tasks.sort(key=lambda t: t[0])

    any_moved = any(t[2] in ("started", *_DONE) for t in tasks)
    all_done = bool(tasks) and all(t[2] in _DONE for t in tasks)
    has_pr = any(isinstance(u, str) and pr_re.match(u) for u in snap.get("attachments") or [])

    plan = [
        _entry("Design", "completed" if has_spec else "inProgress"),
        _entry("Spec", "completed" if has_plan else "inProgress" if has_spec else "pending"),
        _entry("Plan", "completed" if any_moved
               else "inProgress" if has_plan else "pending"),
    ]
    for _n, title, state, labels in tasks[:TASK_ENTRIES_MAX]:
        # Case-insensitive, like linear_task_state's label lookup.
        blocked = any(isinstance(n, str) and n.casefold() == blocked_label.casefold()
                      for n in labels)
        suffix = " (blocked)" if blocked else ""
        plan.append(_entry(title + suffix, _TASK_STATUS.get(state, "pending")))
    if len(tasks) > TASK_ENTRIES_MAX:
        plan.append(_entry(f"… {len(tasks) - TASK_ENTRIES_MAX} more tasks", "pending"))
    plan.append(_entry("Pull request", "completed" if has_pr
                       else "inProgress" if all_done else "pending"))
    return plan


__all__ = ["CONTENT_MAX", "TASK_ENTRIES_MAX", "TITLE_MAX", "build_plan", "session_title"]
