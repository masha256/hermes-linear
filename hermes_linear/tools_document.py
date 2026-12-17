"""``linear_document`` (RET-122 spec §1.2, §2; RET-164): read, create and edit Linear
documents as the app.

- ``get`` is a read: it runs ungated (outside a Linear session too, even when
  ``outside_session_writes`` is ``deny``; spec §2.3) and never records a target.
- ``create`` attaches to ``issue``, ``project``, ``team``, ``cycle`` (of the session
  ticket's team), ``release``, as a page under ``parent``, or (none) to the session ticket;
  at most one (RET-310 spec §4). An issue goes through ``_writable``; a project, team,
  cycle or release is always a target (Q3, spec §2.1); a parent is in scope iff
  ``_in_scope``. A document with the same title (stripped, case-sensitive) in that place
  is ``ALREADY_EXISTS`` before the gate. A document created from a Linear session is
  recorded in ``created_documents`` against the session ticket (spec §2.2).
- ``get`` also gives the ``container`` (``{kind, name}``), ``parent`` and ``pages``.
- ``update`` runs without asking when the document's issue is in scope or this session
  ticket's tools created it; otherwise the document is a target (``- document "<title>"``).
  It sends only ``title`` / ``content`` (never ``issueId``, ``projectId``, ``trashed`` or
  ``hiddenAt``).

Every read, resolution, duplicate check and scope check comes before ``_check_gate``, so a
first pass that needs approval writes nothing. Built on ``agent_tools``' ``_tool``
machinery; like ``tools_relation``, this module registers itself at its end (Ruling R3).
"""

from __future__ import annotations

import re
from typing import Any, Callable

from . import agent_tools, directory, issue_fields, sync
from .agent_tools import _Refusal

#: ``create`` / ``update`` with a title starting ``Spec:`` or ``Plan:`` (after strip,
#: case-sensitive): ``BAD_ARGS`` before any read or gate (Ruling 11, spec §1.2).
RESERVED_TITLE_MESSAGE = (
    "Titles starting with 'Spec:' or 'Plan:' are reserved for the documents "
    "linear_sync_spec / linear_sync_plan write; sync the file with them instead, or pick "
    "another title.")

#: ``get`` cuts ``content`` here (with ``content_truncated`` / ``content_length``).
DOCUMENT_CONTENT_MAX = 50_000

ACTIONS = ("get", "create", "update")

#: ``create``'s container arguments; at most one may be non-null (spec §4).
CONTAINERS = ("issue", "project", "team", "cycle", "release", "parent")

#: The arguments each action takes besides ``action``; any other one is ``BAD_ARGS``.
_ARGS: dict[str, frozenset[str]] = {
    "get": frozenset({"id"}),
    "create": frozenset({"title", "content", *CONTAINERS}),
    "update": frozenset({"id", "title", "content"}),
}

_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                      r"[0-9a-fA-F]{12}$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")
_URL_RE = re.compile(r"^https://linear\.app/[^/?#\s]+/document/([^/?#\s]+)/?(?:[?#].*)?$")


def doc_ref(raw: str) -> str:
    """A document reference for ``document(id:)``: a UUID or slug id as given (stripped);
    a ``https://linear.app/<ws>/document/<slug>-<slugId>`` URL gives its last ``-``
    segment (query and fragment dropped). Anything else is ``BAD_ARGS``."""
    ref = raw.strip() if isinstance(raw, str) else ""
    if _UUID_RE.match(ref) or _SLUG_RE.match(ref):
        return ref
    m = _URL_RE.match(ref)
    if m:
        slug = m.group(1).rsplit("-", 1)[-1]
        if _SLUG_RE.match(slug):
            return slug
    raise _Refusal("BAD_ARGS")


def _parse(args: dict) -> dict:
    action = args.get("action")
    if action not in ACTIONS:
        raise _Refusal("BAD_ARGS")
    # An argument of another action never silently drops input (spec §1.2, §3). A null one
    # carries none, so it counts as absent.
    if any(v is not None for k, v in args.items() if k != "action" and k not in _ARGS[action]):
        raise _Refusal("BAD_ARGS")
    out: dict[str, Any] = {"action": action}
    if action in ("get", "update"):
        out["id"] = doc_ref(agent_tools._req_str(args, "id"))
    if action == "get":
        return out
    title = agent_tools._opt_str(args, "title")
    if title is not None and not title.strip():
        raise _Refusal("BAD_ARGS")
    if title is not None and title.strip().startswith(sync.SYNC_TITLE_PREFIXES):
        raise _Refusal("BAD_ARGS", extra={"message": RESERVED_TITLE_MESSAGE})
    content = agent_tools._opt_str(args, "content")  # may be empty
    if action == "update":
        if title is None and content is None:
            raise _Refusal("BAD_ARGS")
        out["fields"] = {k: v for k, v in (("title", title), ("content", content))
                         if v is not None}
        return out
    if title is None or content is None:
        raise _Refusal("BAD_ARGS")
    # At most one container (spec §4); a null one counts as absent.
    box: list[tuple[str, Any]] = []
    for kind in CONTAINERS:
        ref = agent_tools._opt_str(args, kind)
        if ref is None:
            continue
        if not ref.strip():
            raise _Refusal("BAD_ARGS")
        ref = ref.strip()
        if kind == "cycle":
            ref = issue_fields._cycle(ref)  # a digit string is the cycle's number
        elif kind == "parent":
            ref = doc_ref(ref)
        box.append((kind, ref))
    if len(box) > 1:
        raise _Refusal("BAD_ARGS")
    out.update(title=title.strip(), content=content, box=box[0] if box else None)
    return out


async def _document(ctx: agent_tools.ToolContext, ref: str) -> dict:
    doc = await ctx.client.document_get(ref)
    if not doc:
        raise _Refusal("DOCUMENT_NOT_FOUND")
    return doc


async def _get(ctx: agent_tools.ToolContext, a: dict) -> dict:
    doc = await _document(ctx, a["id"])
    issue, project = doc.get("issue"), doc.get("project")
    container, parent = doc.get("container"), doc.get("parent")
    out = {"id": doc.get("id"), "title": doc.get("title"), "url": doc.get("url"),
           "content": doc.get("content") or "",
           "issue": ({"identifier": issue.get("identifier"), "title": issue.get("title")}
                     if issue else None),
           "project": {"name": project.get("name")} if project else None,
           "creator": doc.get("creator"), "updated_at": doc.get("updated_at"),
           # spec §4: an initiative the app may not read has kind but no name
           "container": ({"kind": container.get("kind"), "name": container.get("name")}
                         if container else None),
           "parent": ({"id": parent.get("id"), "title": parent.get("title")}
                      if parent else None),
           "pages": [{"id": p.get("id"), "title": p.get("title")}
                     for p in doc.get("pages") or []]}
    if len(out["content"]) > DOCUMENT_CONTENT_MAX:
        out["content_length"] = len(out["content"])
        out["content"] = out["content"][:DOCUMENT_CONTENT_MAX]
        out["content_truncated"] = True
    return {"ok": True, "document": out}


def _store(ctx: agent_tools.ToolContext) -> Any:
    return getattr(ctx.adapter, "_store", None)


def _target(ctx: agent_tools.ToolContext, id: str, kind: str,  # noqa: A002
            name: str | None) -> None:
    """``id`` (a document, team, cycle or release) is outside the session's scope: approved
    on this pass, recorded on a first pass (``- <kind> "<name>"``; the body's
    ``_check_gate`` then asks), else ``OUT_OF_SCOPE`` (spec §2.1; guarded as
    ``agent_tools._scope_target``)."""
    if agent_tools._target_ok(ctx, id):
        return
    if ctx.gate is None or ctx.gate.approved:
        raise _Refusal("OUT_OF_SCOPE")
    ctx.gate.record_target(id, kind, name or id)


def _document_target(ctx: agent_tools.ToolContext, doc: dict) -> None:
    _target(ctx, doc["id"], "document", doc.get("title") or doc["id"])


async def _container(ctx: agent_tools.ToolContext, kind: str, ref: Any) -> tuple[str, Any]:
    """The container ``create`` writes to: its id and the name the result shows. Every
    resolution and scope check happens here, before the duplicate check and the gate
    (RET-310 spec §4): an issue through ``_writable``; a project, team, cycle or release is
    always a target; a parent document is a target unless ``_in_scope``."""
    names = directory.for_client(ctx.client)
    if kind == "issue":
        issue = await agent_tools._writable(ctx, ref)
        return issue["id"], issue.get("identifier")
    if kind == "project":
        row = await names.resolve("projects", "", ref, issue_fields._by_name)
        agent_tools._scope_target(ctx, row, "project")  # always a target (Q3)
        return row["id"], row.get("name")
    if kind == "team":
        row = await names.resolve("teams", "", ref, issue_fields._by_team)
        _target(ctx, row["id"], "team", row.get("key"))
        return row["id"], row.get("key")
    if kind == "cycle":
        if agent_tools._treeless(ctx):
            raise _Refusal("BAD_ARGS")  # no session ticket, so no team to look it up in
        home = await ctx.client.issue_get(ctx.session_issue_id)
        row = await names.resolve("cycles", (home.get("team") or {}).get("id") or "", ref,
                                  issue_fields._by_cycle)
        name = row.get("name") or str(row.get("number"))
        _target(ctx, row["id"], "cycle", name)
        return row["id"], name
    if kind == "release":
        row = await names.resolve("releases", "", ref, issue_fields._by_name)
        _target(ctx, row["id"], "release", row.get("name"))
        return row["id"], row.get("name")
    doc = await _document(ctx, ref)  # parent
    # With no tree nothing is in scope (as for ``update``).
    if agent_tools._treeless(ctx) or not await _in_scope(ctx, doc):
        _document_target(ctx, doc)
    return doc["id"], doc.get("title")


async def _create(ctx: agent_tools.ToolContext, a: dict) -> dict:
    treeless = agent_tools._treeless(ctx)
    if not treeless and (not ctx.is_linear or not ctx.session_issue_id):
        raise _Refusal("NOT_LINEAR_SESSION")
    if a["box"] is None and treeless:
        raise _Refusal("BAD_ARGS")  # no session ticket to attach to
    kind, ref = a["box"] or ("issue", ctx.session_issue_id)
    box_id, shown = await _container(ctx, kind, ref)
    for d in await ctx.client.documents_in(kind, box_id):
        if (d.get("title") or "").strip() == a["title"]:
            raise _Refusal("ALREADY_EXISTS", extra={"document_id": d.get("id"),
                                                    "url": d.get("url")})
    agent_tools._check_gate(ctx)
    made = await ctx.client.document_create(a["title"], a["content"],
                                            **{f"{kind}_id": box_id})
    store = _store(ctx)
    if ctx.session_issue_id and not treeless and store is not None:
        store.record_document(ctx.session_issue_id, made["id"])
    return {"ok": True, "document_id": made["id"], "url": made.get("url"), kind: shown}


async def _in_scope(ctx: agent_tools.ToolContext, doc: dict) -> bool:
    """Linear session only: the document was created from this session ticket, or its
    issue passes ``check_write_scope``. Any refusal code but ``OUT_OF_SCOPE`` refuses."""
    store = _store(ctx)
    if store is not None and doc["id"] in store.documents_by(ctx.session_issue_id):
        return True
    issue = doc.get("issue")
    if not issue or not issue.get("id"):
        return False
    code = await agent_tools.check_write_scope(ctx, issue["id"])
    if code is not None and code != "OUT_OF_SCOPE":
        raise _Refusal(code)
    return code is None


async def _update(ctx: agent_tools.ToolContext, a: dict) -> dict:
    treeless = agent_tools._treeless(ctx)
    if not treeless and (not ctx.is_linear or not ctx.session_issue_id):
        raise _Refusal("NOT_LINEAR_SESSION")
    doc = await _document(ctx, a["id"])
    # With no tree (outside a Linear session, or a Linear chat) nothing is in scope: every
    # update is a target (spec §2.3; RET-309 spec §6).
    if treeless or not await _in_scope(ctx, doc):
        _document_target(ctx, doc)
    agent_tools._check_gate(ctx)
    out = await ctx.client.document_update(doc["id"], a["fields"])
    return {"ok": True, "document_id": out["id"], "url": out.get("url")}


async def _write(ctx: agent_tools.ToolContext, a: dict) -> dict:
    return await (_create if a["action"] == "create" else _update)(ctx, a)


_read_tool = agent_tools._tool(_parse, _get)
_write_tool = agent_tools._tool(_parse, _write, gated="linear_document")


def linear_document(args: Any = None, **kw: Any) -> dict:
    """``get`` runs ungated (a read); ``create`` / ``update`` through the gate."""
    if isinstance(args, dict) and args.get("action") == "get":
        return _read_tool(args, **kw)
    return _write_tool(args, **kw)


SCHEMAS: dict[str, dict] = {
    "linear_document": {
        "name": "linear_document",
        "description": (
            "Read, create or edit a Linear document as the Linear app. get (id): title, "
            "url, content (cut at 50,000 chars with content_truncated and content_length), "
            "its issue or project, creator, container ({kind, name}; kind issue, project, "
            "team, cycle, release, initiative, workspace or personal), parent and its first "
            "50 pages. create (title, content; at most one of issue, project, team, cycle, "
            "release, parent, else the session ticket) makes a document there, or a page "
            "under parent; a document with the same title in that place is ALREADY_EXISTS "
            "with its document_id and url, and nothing is written. update (id; title and/or "
            "content) edits in place, never moves or deletes. A title starting 'Spec:' or "
            "'Plan:' is BAD_ARGS (reserved for linear_sync_spec / linear_sync_plan). A "
            "document on an in-scope issue, a page under one, or one created from this "
            "ticket needs no approval; one on a project, team, cycle or release always does. "
            "No initiative, workspace or personal documents. DOCUMENT_NOT_FOUND for an "
            "unknown id or parent. "
            + agent_tools._GATED_NOTE),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": list(ACTIONS),
                       "description": "get, create or update."},
            "id": {"type": "string", "description": (
                "get/update: document UUID, slug id, or its linear.app/<ws>/document/ URL.")},
            "title": {"type": "string", "description": "create (required) / update."},
            "content": {"type": "string", "description": (
                "Markdown; create (required, may be empty) / update (replaces the body).")},
            "issue": {"type": "string", "description": "create: attach to this issue. "
                                                       + agent_tools._ISSUE_REF},
            "project": {"type": "string",
                        "description": "create: attach to this project (UUID or name)."},
            "team": {"type": "string",
                     "description": "create: attach to this team (key, name or UUID)."},
            "cycle": {"type": "string", "description": (
                "create: attach to this cycle of the session ticket's team (number, name "
                "or UUID).")},
            "release": {"type": "string",
                        "description": "create: attach to this release (name or UUID)."},
            "parent": {"type": "string", "description": (
                "create: a page under this document (UUID, slug id or URL).")},
        }, "required": ["action"]},
    },
}

HANDLERS: dict[str, Callable[..., dict]] = {"linear_document": linear_document}

# Register with ``agent_tools`` (Ruling R3). ``update`` keeps the placeholder slot, so the
# roster order does not depend on which module was imported first.
agent_tools.TOOL_SCHEMAS.update(SCHEMAS)
agent_tools.TOOL_HANDLERS.update(HANDLERS)
for _tool_name, _handler in HANDLERS.items():
    setattr(agent_tools, _tool_name, _handler)
