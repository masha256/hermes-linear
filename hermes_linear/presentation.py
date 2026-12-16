"""Workbench session presentation (RET-308): the session title, the superpowers plan and
the PR link.

The builders here are pure: no I/O and no logging. ``build_plan`` takes the dict that
``LinearClient.presentation_snapshot`` returns and the app's Linear user id.
``PlanRebuilder`` queues the read-build-write of a superpowers session's plan.
``add_pr_link`` puts a PR on an agent session (spec §3).
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from .constants import ACK_TIMEOUT_S
from .sync import MANAGED_TITLE_RE, SYNC_TITLE_PREFIXES

log = logging.getLogger(__name__)

TITLE_MAX = 255
CONTENT_MAX = 10_000
#: Task entries shown before the ``… N more tasks`` entry; with Design, Spec, Plan, the
#: overflow entry and Pull request the plan stays within Linear's 100 entries.
TASK_ENTRIES_MAX = 95

#: A GitHub pull request URL (RET-120 spec §1.5): ``linear_attach`` links it with
#: ``attachmentLinkGitHubPR``, and it is the session's PR link (RET-308 §3). Lives here,
#: not in ``tools_attach``, so the router can use it without importing the tool modules
#: (``agent_tools`` imports ``adapter``, which imports the router).
GITHUB_PR_RE = re.compile(r"^https://github\.com/[^/]+/[^/]+/pull/\d+(?:[/?#].*)?$")
#: The label of a PR on the agent session (``addedExternalUrls``).
PR_LINK_LABEL = "Pull request"
#: Bound on one PR link write: inside a tool call's budget and Linear's webhook window.
PR_LINK_TIMEOUT_S = ACK_TIMEOUT_S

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


#: Bound on the snapshot read: a rebuild holds its session's write queue while it runs.
PLAN_READ_TIMEOUT_S = 30.0
#: Tools whose ``{"ok": true}`` result triggers a rebuild (spec §1.2).
REBUILD_TOOLS = frozenset({"linear_sync_spec", "linear_sync_plan", "linear_task_state"})
#: A ``skill_view`` of a skill whose name ends with this marks a superpowers session.
SKILL_NAME_SUFFIX = "manage-superpowers"


class PlanRebuilder:
    """Queues superpowers plan rebuilds on the adapter's per-session write queue
    (``adapter.outbound.writes``), so a rebuild never races the session's activities.

    At most one rebuild is pending per agent session: a request while one is queued and not
    yet started is absorbed by it. The snapshot is read when the queued write runs, never
    when it is requested. A failed read or write logs one WARNING (session id and error type)
    and leaves the stored plan as it was."""

    def __init__(self, adapter) -> None:
        self.a = adapter
        self.pending: dict[str, object] = {}  # agent session -> its queued, unstarted write

    def request(self, sid: str, issue_id: str) -> None:
        """Synchronous, on the loop."""
        if sid in self.pending:
            return
        if self.a._client is None or self.a._activity_writer is None:
            return
        token = object()
        self.pending[sid] = token
        fut = self.a.outbound.writes.submit(sid, lambda: self._run(sid, issue_id, token))
        # A queue reset (disconnect) fails the write without running it: release the flag.
        fut.add_done_callback(lambda _f: self._release(sid, token))

    def _release(self, sid: str, token: object) -> None:
        if self.pending.get(sid) is token:
            del self.pending[sid]

    async def _run(self, sid: str, issue_id: str, token: object) -> bool:
        self._release(sid, token)  # started: a later request queues a new read
        try:
            client, writer, rctx = self.a._client, self.a._activity_writer, self.a._router_ctx
            if client is None or writer is None or rctx is None:
                return True
            snap = await asyncio.wait_for(client.presentation_snapshot(issue_id),
                                          PLAN_READ_TIMEOUT_S)
            await writer.update_plan(sid, build_plan(snap, rctx.app_user_id))
        except Exception as exc:  # noqa: BLE001 - a presentation write never fails a turn
            log.warning("linear: plan rebuild for session %s failed: %s", sid,
                        type(exc).__name__)
        return True


async def add_pr_link(client: Any, sid: str, url: str) -> None:
    """Add ``{label: "Pull request", url}`` to agent session ``sid`` (spec §3). Linear
    de-duplicates a re-added URL. Bounded by ``PR_LINK_TIMEOUT_S``; never raises: a failure
    logs one WARNING with the session id and error type only."""
    try:
        await asyncio.wait_for(
            client.update_session(sid, added_external_urls=[{"label": PR_LINK_LABEL,
                                                             "url": url}]),
            PR_LINK_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - a presentation write never fails a caller
        log.warning("linear: PR link on session %s failed: %s", sid, type(exc).__name__)


__all__ = ["CONTENT_MAX", "GITHUB_PR_RE", "PLAN_READ_TIMEOUT_S", "PR_LINK_LABEL",
           "PR_LINK_TIMEOUT_S", "REBUILD_TOOLS", "SKILL_NAME_SUFFIX", "TASK_ENTRIES_MAX",
           "TITLE_MAX", "PlanRebuilder", "add_pr_link", "build_plan", "session_title"]
