"""``linear_initiative`` (RET-311 spec §4.2; RET-354): read Linear initiatives and post
initiative updates as the app.

- The initiative is ``initiative`` (a name or UUID, through the directory's
  ``initiatives`` kind); without it the session ticket's project's initiatives
  (``project.initiatives``): exactly one is used, none or several is
  ``INITIATIVE_NOT_FOUND`` with those (or all) as ``candidates``. With no tree (outside a
  Linear session, or a Linear chat; ``agent_tools._treeless``) there is no default.
- ``get`` and ``list`` are reads: they run ungated (outside a Linear session too, even
  when ``outside_session_writes`` is ``deny``) and never record a target. ``get`` cuts the
  description and each update body at ``INITIATIVE_BODY_MAX`` and caps the result as
  ``linear_issue_get``'s (``tools_read.trim``: the oldest updates go first). ``list`` gives
  at most ``INITIATIVE_LIST_MAX`` rows ordered by name.
- ``post_update`` always asks (Q3, as every ``linear_project`` write): the initiative is
  recorded as a target (``- initiative "<name>"``) even when it is the session ticket's own.
  Not idempotent. Inside a Linear session it needs the session ticket
  (``NOT_LINEAR_SESSION``), outside ``outside_session_writes`` applies.
- A token that predates the initiative scopes (the client's ``MISSING_SCOPE``) answers
  ``MISSING_SCOPE`` with ``MISSING_SCOPE_MESSAGE``.

Every read, resolution and scope step comes before ``_check_gate``, so a first pass that
needs approval writes nothing. Like ``tools_project``, this module registers itself at its
end (Ruling R3).
"""

from __future__ import annotations

from typing import Any, Callable, Coroutine

from . import agent_tools, directory, issue_fields, tools_read
from .agent_tools import _Refusal
from .linear_client import LinearError

INITIATIVE_BODY_MAX = 4_000
INITIATIVE_UPDATES_DEFAULT = 3
INITIATIVE_UPDATES_MAX = 20
INITIATIVE_LIST_MAX = 50

ACTIONS = ("get", "list", "post_update")

#: ``list``'s ``status`` filter (Linear's ``InitiativeStatus``, matched case-insensitively).
STATUSES = ("planned", "active", "completed")

#: The agent's health names and Linear's own, to ``InitiativeUpdateHealthType`` (the same
#: values as ``tools_project.HEALTH``; a copy, since either module may be imported first).
HEALTH = {"on_track": "onTrack", "at_risk": "atRisk", "off_track": "offTrack",
          "onTrack": "onTrack", "atRisk": "atRisk", "offTrack": "offTrack"}

MISSING_SCOPE_MESSAGE = (
    "This install's Linear token predates the initiative scopes: restart the gateway so the "
    "plugin fetches a token with initiative:read/initiative:write.")

#: The arguments each action takes besides ``action``; any other non-null one is ``BAD_ARGS``.
_ARGS: dict[str, frozenset[str]] = {
    "get": frozenset({"initiative", "updates"}),
    "list": frozenset({"status"}),
    "post_update": frozenset({"initiative", "body", "health"}),
}


def _parse(args: dict) -> dict:
    action = args.get("action")
    if action not in ACTIONS:
        raise _Refusal("BAD_ARGS")
    # A null argument of another action carries nothing, so it counts as absent.
    if any(v is not None for k, v in args.items() if k != "action" and k not in _ARGS[action]):
        raise _Refusal("BAD_ARGS")
    out: dict[str, Any] = {"action": action}
    if action == "list":
        status = agent_tools._opt_str(args, "status")
        if status is not None and status.strip().casefold() not in STATUSES:
            raise _Refusal("BAD_ARGS")
        out["status"] = status.strip().casefold() if status is not None else None
        return out
    ref = agent_tools._opt_str(args, "initiative")
    if ref is not None and not ref.strip():
        raise _Refusal("BAD_ARGS")
    out["initiative"] = ref.strip() if ref is not None else None
    if action == "get":
        n = args.get("updates")
        if n is None:
            n = INITIATIVE_UPDATES_DEFAULT
        if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= INITIATIVE_UPDATES_MAX:
            raise _Refusal("BAD_ARGS")
        out["updates"] = n
        return out
    body = agent_tools._req_str(args, "body")
    health = agent_tools._opt_str(args, "health")
    if health is not None and health not in HEALTH:
        raise _Refusal("BAD_ARGS")
    out.update(body=body, health=HEALTH[health] if health is not None else None)
    return out


async def _initiative(ctx: agent_tools.ToolContext, ref: str | None) -> dict:
    """The initiative ``{id, name}``: ``ref`` resolved through the directory; else the
    session ticket's project's only initiative. None of them: ``INITIATIVE_NOT_FOUND`` with
    the project's initiatives (several) or every initiative as ``candidates``."""
    names = directory.for_client(ctx.client)
    if ref is not None:
        row = await names.resolve("initiatives", "", ref, issue_fields._by_name)
        return {"id": row["id"], "name": row.get("name") or row["id"]}
    if ctx.session_issue_id and not agent_tools._treeless(ctx):
        issue = await ctx.client.issue_get(ctx.session_issue_id)
        project = issue.get("project") or {}
        if project.get("id"):
            rows = await ctx.client.project_initiatives(project["id"])
            if len(rows) == 1:
                return {"id": rows[0]["id"], "name": rows[0].get("name") or rows[0]["id"]}
            if rows:
                raise directory.miss("initiatives", rows, "")
    raise directory.miss("initiatives", await names.rows("initiatives"), "")


def _cut(row: dict, key: str, flag: str) -> dict:
    text = row.get(key) or ""
    if len(text) > INITIATIVE_BODY_MAX:
        return {**row, key: text[:INITIATIVE_BODY_MAX], flag: True}
    return {**row, key: text}


async def _get(ctx: agent_tools.ToolContext, a: dict) -> dict:
    initiative = await _initiative(ctx, a["initiative"])
    detail = await ctx.client.initiative_detail(initiative["id"], a["updates"])
    detail = _cut(detail, "description", "description_truncated")
    detail["updates"] = [_cut(u, "body", "body_truncated") for u in detail.get("updates") or []]
    return tools_read.trim({"ok": True, "initiative": detail}, node="initiative",
                           items="updates", flag="updates_truncated")


async def _list(ctx: agent_tools.ToolContext, a: dict) -> dict:
    rows = await ctx.client.initiatives()
    if a["status"] is not None:
        rows = [r for r in rows if str(r.get("status") or "").casefold() == a["status"]]
    out: dict[str, Any] = {"ok": True, "initiatives": rows[:INITIATIVE_LIST_MAX]}
    if len(rows) > INITIATIVE_LIST_MAX:
        out["truncated"] = True
    return out


async def _post_update(ctx: agent_tools.ToolContext, a: dict) -> dict:
    # A Linear call needs its ticket (as linear_project), unless it has no tree.
    if not agent_tools._treeless(ctx) and (not ctx.is_linear or not ctx.session_issue_id):
        raise _Refusal("NOT_LINEAR_SESSION")
    initiative = await _initiative(ctx, a["initiative"])
    # Always asks (Q3): approved on this pass, recorded on a first pass, else OUT_OF_SCOPE.
    agent_tools._scope_target(ctx, initiative, "initiative")
    agent_tools._check_gate(ctx)
    made = await ctx.client.initiative_update_create(initiative["id"], a["body"], a["health"])
    return {"ok": True, "update_id": made["id"], "url": made.get("url")}


Body = Callable[[agent_tools.ToolContext, dict], Coroutine[Any, Any, dict]]


def _scoped(body: Body) -> Body:
    """``body`` with the client's ``MISSING_SCOPE`` answered with the restart hint."""
    async def run(ctx: agent_tools.ToolContext, a: dict) -> dict:
        try:
            return await body(ctx, a)
        except LinearError as exc:
            if exc.code != "MISSING_SCOPE":
                raise
            raise _Refusal("MISSING_SCOPE", extra={"message": MISSING_SCOPE_MESSAGE}) from None
    return run


async def _read(ctx: agent_tools.ToolContext, a: dict) -> dict:
    return await (_get if a["action"] == "get" else _list)(ctx, a)


_read_tool = agent_tools._tool(_parse, _scoped(_read))
_write_tool = agent_tools._tool(_parse, _scoped(_post_update), gated="linear_initiative")


def linear_initiative(args: Any = None, **kw: Any) -> dict:
    """``get`` / ``list`` run ungated (reads); ``post_update`` through the gate."""
    if isinstance(args, dict) and args.get("action") in ("get", "list"):
        return _read_tool(args, **kw)
    return _write_tool(args, **kw)


SCHEMAS: dict[str, dict] = {
    "linear_initiative": {
        "name": "linear_initiative",
        "description": (
            "Read Linear initiatives or post an initiative update, as the Linear app. "
            "initiative is a name or UUID; without it, the initiative of the session "
            "ticket's project when it has exactly one (none, several, or outside a Linear "
            "session: INITIATIVE_NOT_FOUND with candidates). get (updates? 0-20, default "
            "3): status, health, owner, target_date, description, parent, sub-initiatives, "
            "projects, documents and the newest updates (description and bodies cut at "
            "4,000 chars). list (status? planned, active or completed): up to 50 "
            "initiatives by name, truncated: true past that. post_update (body; health?): "
            "posts to the whole initiative, which sets its health; a re-run posts again. "
            "Every post_update needs approval, the session's own initiative included. "
            "MISSING_SCOPE: the gateway needs a restart to fetch the initiative scopes. "
            + agent_tools._GATED_NOTE),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": list(ACTIONS),
                       "description": "get, list or post_update."},
            "initiative": {"type": "string", "description": "Initiative name or UUID."},
            "updates": {"type": "integer", "description": (
                "get: how many of the newest initiative updates (0-20, default 3).")},
            "status": {"type": "string", "enum": list(STATUSES),
                       "description": "list: only initiatives with this status."},
            "body": {"type": "string", "description": "post_update (required): markdown."},
            "health": {"type": "string", "enum": list(HEALTH),
                       "description": "post_update: the initiative's health."},
        }, "required": ["action"]},
    },
}

HANDLERS: dict[str, Callable[..., dict]] = {"linear_initiative": linear_initiative}

# Register with ``agent_tools`` (Ruling R3). ``update`` keeps the placeholder slot, so the
# roster order does not depend on which module was imported first.
agent_tools.TOOL_SCHEMAS.update(SCHEMAS)
agent_tools.TOOL_HANDLERS.update(HANDLERS)
for _tool_name, _handler in HANDLERS.items():
    setattr(agent_tools, _tool_name, _handler)
