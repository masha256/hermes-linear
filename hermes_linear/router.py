"""Webhook router: turn a verified Linear webhook payload into decisions.

Spec §6.1–6.4. ``route`` is pure apart from ``ctx.allowed`` and store calls:
no network and no Hermes calls (``uploads`` is imported for its parser only). It records
sessions and ticket placeholders
(events may arrive before ``Issue create``) and fills name caches, but never
changes a ticket's mode itself — that is what ``SetMode`` decisions are for;
the adapter applies decisions in order before routing the next event.

Hermes session keys (spec §6.1) derive only from the store and the payload,
so they survive a gateway restart (Review Focus 3):

* delegated ticket: ``chat_id = <issueId>:<generation>``, no thread;
* @mention on a non-delegated ticket: ``chat_id = <issueId>``,
  ``thread_id = <agentSessionId>``.

``route`` dispatches on payload ``type`` via ``_HANDLERS``. Data-change
types (``Issue``, ``Comment``, ``Attachment``, ``Project``, ``ProjectUpdate``,
``Document``)
pass the echo filter first and feed the context collector (spec §7.2–7.4):
only tickets in mode ``delegated`` collect context; bots are context-only and
exempt from the allowlist; denied humans are dropped.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .access import REFUSAL_TEXT
from .constants import DELEGATION_WAIT_S, DESCRIPTION_SNIPPET, PAYLOAD_LOG_CAP
from .guidance import normalise as normalise_guidance
from .models import (
    AddContext,
    AwaitDelegation,
    ContextItem,
    Decision,
    DocReply,
    Fatal,
    Ignore,
    Interrupt,
    LinkPR,
    Refuse,
    Reply,
    ResolveControl,
    SetMode,
    SetTitle,
    StartTurn,
)
from .presentation import GITHUB_PR_RE, session_title
from .store import SessionRow, Store, Ticket
from .uploads import find as find_uploads
from .uploads import strip_elements

log = logging.getLogger(__name__)

ACK_TEXT = "On it"
DEFAULT_AUTHOR = "Linear user"
_TERMINAL_STATES = ("completed", "canceled")


@dataclass
class RouterContext:
    store: Store
    app_user_id: str
    allowed: Callable[[str | None], Awaitable[bool]]
    # The app user's Linear handle (``displayName``), for spotting @mentions in
    # plain comments (R18). Optional for backward compatibility.
    app_user_handle: str | None = None
    # RET-107: ``(issue_id, payload title or None) -> parent identifier`` when the issue is
    # an app-managed ``T<n> · <name>`` task child of a delegated ticket, else None.
    task_parent: Callable[[str, str | None], Awaitable[str | None]] | None = None
    # RET-343: ``comment id -> {id, title, url, slug_id, content_id, issue_id, identifier}``
    # for a document comment whose payload does not carry its document, or None if unknown.
    document_of: Callable[[str], Awaitable[dict | None]] | None = None


def task_ticket_text(parent: str) -> str:
    return f"This is a task of {parent}; work on it continues in {parent}'s session."


async def _task_parent(ctx: RouterContext, issue_id: str, title: Any) -> str | None:
    """The parent identifier if a delegation of ``issue_id`` must be declined (RET-107).

    Task sub-tickets are never delegated: their work runs in the project ticket's session.
    """
    if ctx.task_parent is None:
        return None
    return await ctx.task_parent(issue_id, title if isinstance(title, str) else None)


# ------------------------------------------------------------------ keys


def ticket_chat_id(issue_id: str, generation: int) -> str:
    return f"{issue_id}:{generation}"


def turn_header(identifier: str, root_comment_id: str | None, author: str) -> str:
    return f"[Linear {identifier} · thread {root_comment_id} · {author}]"


def message_id(agent_session_id: str, activity_id: str) -> str:
    return f"{agent_session_id}:{activity_id}"


# RET-309: an agent session with no issue (a Workbench chat) runs under ``chat:<sid>``.
CHAT_PREFIX = "chat:"


def chat_chat_id(sid: str) -> str:
    return f"{CHAT_PREFIX}{sid}"


def chat_issue(chat_id: object) -> str | None:
    """The Linear issue id of a Hermes chat id: ``None`` for a ``chat:`` key or no input,
    else the part before the first ``:`` (``<issue>`` or ``<issue>:<generation>``)."""
    if not chat_id:
        return None
    key = str(chat_id)
    if key.startswith(CHAT_PREFIX):
        return None
    return key.split(":", 1)[0]


def chat_header(sid: str, author: str) -> str:
    return f"[Linear chat · session {sid} · {author}]"


# ------------------------------------------------------------- dispatcher


async def route(event: dict, ctx: RouterContext) -> list[Decision]:
    handler = _HANDLERS.get(event.get("type") or "")
    if handler is None:
        return [Ignore("unhandled type")]
    return await handler(event, ctx)


# ------------------------------------------------------- small extractors


def _d(obj: Any) -> dict:
    return obj if isinstance(obj, dict) else {}


_THREAD_RE = re.compile(
    r"<(primary-directive-thread|user-request)\b[^>]*>.*?</\1>", re.DOTALL
)
_USER_REQUEST_RE = re.compile(r"<user-request\b[^>]*>(.*?)</user-request>", re.DOTALL)


def _thread_portion(prompt_context: str) -> str:
    """The thread's part of ``promptContext`` (no ``<issue>`` element).

    Prefers the ``<primary-directive-thread>`` and ``<user-request>`` elements;
    falls back to the ``<user-request>`` content, then the raw context.
    """
    parts = [m.group(0) for m in _THREAD_RE.finditer(prompt_context)]
    if parts:
        return "\n\n".join(parts)
    m = _USER_REQUEST_RE.search(prompt_context)
    if m:
        return m.group(1).strip()
    return prompt_context


def _delegation_generation(ticket: Ticket | None, state_type: str | None) -> int:
    """Generation for a (re-)delegation, spec §6.4."""
    if ticket is None or ticket.generation < 1:
        return 1  # never delegated before
    if ticket.mode == "delegated":
        return ticket.generation  # already decided (e.g. by the Issue update)
    if state_type in _TERMINAL_STATES:
        return ticket.generation + 1
    return ticket.generation


def _plugin_created_row(
    store: Store, sid: str, root_comment_id: str | None
) -> SessionRow | None:
    """The plugin-created session row this event belongs to, if any."""
    row = store.session(sid)
    if row is not None and row.plugin_created:
        return row
    if root_comment_id:
        row = store.session_by_root_comment(root_comment_id)
        if row is not None and row.plugin_created:
            return row
    return None


def _session_key(row: SessionRow | None, ticket: Ticket) -> tuple[str, str | None]:
    """Hermes ``(chat_id, thread_id)`` for an existing agent session."""
    if row is not None and row.kind == "mention" and ticket.mode != "delegated":
        return ticket.issue_id, row.agent_session_id
    return ticket_chat_id(ticket.issue_id, max(ticket.generation, 1)), None


# --------------------------------------------------- AgentSessionEvent


def _log_activity_metadata(sid: Any, action: Any, activity: dict) -> None:
    """RET-311 §1.4: the activity's ``sourceMetadata`` / ``contextualMetadata`` at INFO,
    capped at ``PAYLOAD_LOG_CAP``, only when either is present (non-null)."""
    source = activity.get("sourceMetadata")
    contextual = activity.get("contextualMetadata")
    if source is None and contextual is None:
        return
    meta = (f"sourceMetadata={json.dumps(source, default=str)} "
            f"contextualMetadata={json.dumps(contextual, default=str)}")
    log.info("linear: session %s %s activity metadata: %s", sid, action,
             meta[:PAYLOAD_LOG_CAP])


async def _agent_session_event(event: dict, ctx: RouterContext) -> list[Decision]:
    action = event.get("action")
    session = _d(event.get("agentSession"))
    activity = _d(event.get("agentActivity"))
    sid = session.get("id") or activity.get("agentSessionId")
    _log_activity_metadata(sid, action, activity)
    if action not in ("created", "prompted"):
        # RET-308 §5.1 (R14): a dismissal only when ``dismissedAt`` is set. Keys only, never
        # content: this shows what Linear really sends.
        dismissed = bool(session.get("dismissedAt"))
        log.warning("linear: unhandled agent session action %r (agentSession keys %s, "
                    "agentActivity keys %s); %s",
                    action, sorted(session), sorted(activity),
                    "stopping the session" if dismissed else "ignored")
        if not sid or not dismissed:
            return [Ignore(f"unhandled agent session action {action!r}")]
        return [Interrupt(sid)]  # R20: stopped like Stop, one "Stopped."
    # R20 (live test 2026-12-16): archiving a running session or removing the delegate sends
    # a stop signal with dismissedAt set. It is a Stop press, so it takes the Stop path below.
    stop = action == "prompted" and activity.get("signal") == "stop"
    if sid and session.get("dismissedAt") and not stop:  # §5.1: never starts a turn
        # R17: never silent. One WARNING with the sid and action only, never content.
        log.warning("linear: %s on dismissed session %s: stopped, no turn", action, sid)
        return [Interrupt(sid)]

    store = ctx.store
    issue = _d(session.get("issue"))
    issue_id = session.get("issueId") or issue.get("id")
    if not sid:
        # RET-309 §1: never silent. Key names only, never values.
        log.warning("linear: agent session event %r without a session id (agentSession keys "
                    "%s, agentActivity keys %s); ignored",
                    action, sorted(session), sorted(activity))
        return [Ignore("agent session event without session")]
    if "guidance" in event:
        # RET-311 §3.2: before anything is decided (a refused actor's event updates it too:
        # guidance is workspace configuration, not user input). No key: keep what is stored.
        store.set_guidance(sid, normalise_guidance(event["guidance"]))
    is_mention = _d(session.get("sourceMetadata")).get("type") == "comment"
    if not issue_id:
        # Ruling R4: a session the store holds with an issue is a ticket session, not a
        # chat. It takes the ticket path with the stored issue; its row keeps its kind.
        known = store.session(sid)
        if known is None or known.issue_id is None:
            return await _chat_event(event, ctx, sid, session, activity)
        issue_id = known.issue_id
        is_mention = known.kind == "mention"
    root_comment_id = session.get("commentId") or _d(session.get("comment")).get("id")

    if action == "created":
        own = _plugin_created_row(store, sid, root_comment_id)
        if own is not None:
            if own.agent_session_id != sid and store.session(sid) is None:
                # Matched by root comment only: remember the real session id as
                # ours so a later `prompted` on it is classified correctly.
                store.record_session(
                    sid, own.issue_id, own.root_comment_id or root_comment_id,
                    own.kind, plugin_created=True,
                )
            return [Ignore("plugin-created")]

    # Record the session and a ticket placeholder before anything else.
    existing = store.session(sid)
    kind = existing.kind if existing else ("mention" if is_mention else "delegation")
    store.record_session(sid, issue_id, root_comment_id, kind)
    ticket = store.upsert_ticket(
        issue_id,
        identifier=issue.get("identifier"),
        team_id=issue.get("teamId") or _d(issue.get("team")).get("id"),
    )

    actor, author = _actor_and_author(action, session, activity)
    if not actor or not await ctx.allowed(actor):
        return [Refuse(sid, REFUSAL_TEXT)]

    header = turn_header(ticket.identifier or issue_id, root_comment_id, author)

    def turn(chat_id: str, thread_id: str | None, body: str, first: bool,
             scan: str) -> StartTurn:
        return StartTurn(
            agent_session_id=sid,
            activity_id=activity.get("id") or "",
            issue_id=issue_id,
            chat_id=chat_id,
            thread_id=thread_id,
            user_id=actor,
            user_name=author,
            text=f"{header}\n\n{body}",
            first_turn=first,
            ack=ACK_TEXT,
            uploads=tuple(find_uploads(scan)),  # RET-311 §1.1
        )

    if action == "created":
        # RET-311 §3.2: guidance reaches the turn through the pre_llm_call hook only.
        prompt_context = strip_elements(event.get("promptContext") or "", "guidance")
        # RET-311 §1.1: a delegation's or mention session's files are those of the request
        # and thread, never the issue's or the guidance's.
        request = strip_elements(prompt_context, "issue")
        if not is_mention:  # §6.2.1 delegation; adapter appends the snapshot
            parent = await _task_parent(ctx, issue_id, issue.get("title"))
            if parent:  # RET-107: no turn, no delegated mode
                return [Reply(sid, issue_id, task_ticket_text(parent))]
            gen = _delegation_generation(ticket, ticket.state_type)
            out: list[Decision] = [
                SetMode(issue_id, "delegated", gen),
                turn(ticket_chat_id(issue_id, gen), None, prompt_context, True, request),
            ]
            ident = issue.get("identifier") or ticket.identifier
            title = session_title(ident, issue.get("title")) if ident else None
            if title is not None:  # RET-308 §2: set once, here only; a human rename sticks
                out.append(SetTitle(sid, title))
            return out
        if ticket.mode == "delegated":  # §6.2.3 mention joins the ticket session
            body = _thread_portion(prompt_context)
            return [turn(ticket_chat_id(issue_id, ticket.generation), None, body, False, body)]
        return [
            SetMode(issue_id, "mention", ticket.generation),
            turn(issue_id, sid, prompt_context, True, request),
        ]

    # prompted, §6.2.4 in order
    if activity.get("signal") == "stop":
        return [Interrupt(sid)]
    body = _d(activity.get("content")).get("body") or ""
    control = store.control_for_session(sid)
    if control is not None:
        return [ResolveControl(sid, control.request_id, control.kind, actor, body,
                               state=control.state, user_name=author,
                               activity_id=activity.get("id") or "")]
    row = store.session(sid)
    if row is not None and row.kind == "delegation" and ticket.mode != "delegated":
        parent = await _task_parent(ctx, issue_id, issue.get("title"))
        if parent:  # RET-107: a reply in a declined task sub-ticket session
            return [Reply(sid, issue_id, task_ticket_text(parent))]
    chat_id, thread_id = _session_key(row, ticket)
    return [turn(chat_id, thread_id, body, False, body)]


def _actor_and_author(action: Any, session: dict, activity: dict) -> tuple[Any, str]:
    """The acting user id and display name: the creator on ``created``, else the activity's
    user. The name falls back to ``DEFAULT_AUTHOR``."""
    user = _d(activity.get("user"))
    if action == "created":
        creator = _d(session.get("creator"))
        actor = session.get("creatorId") or creator.get("id")
        author = creator.get("name") or user.get("name")
    else:
        actor = activity.get("userId") or user.get("id")
        author = user.get("name")
    return actor, author or DEFAULT_AUTHOR


async def _chat_event(event: dict, ctx: RouterContext, sid: str, session: dict,
                      activity: dict) -> list[Decision]:
    """RET-309 §1: an agent session with no issue (a Workbench chat), ``created`` or
    ``prompted`` (also for a chat the store has never seen). It runs under ``chat:<sid>``
    with no thread, and never touches a ticket: no placeholder, ``SetMode``, ``SetTitle``,
    task-ticket check, ``AwaitDelegation`` or ``LinkPR``."""
    action = event.get("action")
    root_comment_id = session.get("commentId") or _d(session.get("comment")).get("id")
    ctx.store.record_session(sid, None, root_comment_id, "chat")
    if action == "created":
        # Chats are rare and their shape is unknown: every created payload is logged
        # (capped), before the actor check so a refused chat is logged too (ruling R3).
        log.info("linear: chat session %s created (no issue); payload=%s",
                 sid, json.dumps(event, default=str)[:PAYLOAD_LOG_CAP])
    actor, author = _actor_and_author(action, session, activity)
    if not actor or not await ctx.allowed(actor):
        return [Refuse(sid, REFUSAL_TEXT)]

    body = _d(activity.get("content")).get("body") or ""
    if action == "created":
        body = (event.get("promptContext") or body
                or _d(session.get("comment")).get("body") or "")
        body = strip_elements(body, "guidance")  # RET-311 §3.2 (and so §1.1's scan)
        scan = body
    else:
        scan = body
        if activity.get("signal") == "stop":
            return [Interrupt(sid)]
        control = ctx.store.control_for_session(sid)
        if control is not None:
            return [ResolveControl(sid, control.request_id, control.kind, actor, body,
                                   state=control.state, user_name=author,
                                   activity_id=activity.get("id") or "")]
    return [StartTurn(
        agent_session_id=sid,
        activity_id=activity.get("id") or "",
        issue_id=None,
        chat_id=chat_chat_id(sid),
        thread_id=None,
        user_id=actor,
        user_name=author,
        text=f"{chat_header(sid, author)}\n\n{body}",
        first_turn=action == "created",
        ack=ACK_TEXT,
        uploads=tuple(find_uploads(scan)),
    )]


# ------------------------------------------------------ data-change shared


def _is_echo(event: dict, me: str) -> bool:
    """Spec §7.2: the event's actor / comment author is the app user."""
    data = _d(event.get("data"))
    return me in (
        _d(event.get("actor")).get("id"),
        data.get("userId"),
        _d(data.get("user")).get("id"),
    )


def _actor_name(event: dict) -> str:
    return _d(event.get("actor")).get("name") or "Linear"


def _at(event: dict) -> str:
    data = _d(event.get("data"))
    return event.get("createdAt") or data.get("updatedAt") or data.get("createdAt") or ""


def _snippet(text: Any) -> str | None:
    if text is None:
        return None
    return str(text)[:DESCRIPTION_SNIPPET]


# Explicit bot/automation actor types (compared case-insensitively). SDL:
# ``union EntityActorWebhookPayload = ExternalUserActorWebhookPayload |
# IntegrationActorWebhookPayload | OauthClientActorWebhookPayload |
# UserActorWebhookPayload``; ``ActorBot.type`` is documented as "Source
# category, such as integration, oauthClient, workflow, or ai". External users
# and unknown types are NOT bots: they are humans that must pass the allowlist.
_BOT_ACTOR_TYPES = frozenset({"integration", "oauthclient", "oauth_client", "workflow", "ai"})


def _explicit_bot(event: dict) -> bool:
    """True only on an explicit bot signal: ``botActor`` set or a bot actor type.

    ``data.botActor`` is an entity field, so it only says who triggered the
    event for a Comment (it credits the comment's author). On an Issue it is
    "the bot that created the issue" and on other entities it is likewise not
    the triggering actor, so it is ignored there: a human editing a
    bot-created issue must still pass the allowlist. Event-level ``botActor``
    and ``actor.type`` apply to every event type.
    """
    if event.get("botActor"):
        return True
    if event.get("type") == "Comment" and _d(event.get("data")).get("botActor"):
        return True
    actor_type = _d(event.get("actor")).get("type")
    return isinstance(actor_type, str) and actor_type.lower() in _BOT_ACTOR_TYPES


def _human_actor_id(event: dict) -> str | None:
    """The id a human actor must pass the allowlist with (fail-closed).

    ``user`` actor -> its id; an external/unknown actor type -> its id (it is
    not on the allowlist, so it is dropped); a bot actor -> None. With no actor
    at all (the SDL allows a null actor), a Comment falls back to its author
    ``data.userId`` / ``data.user.id``; anything else -> None.
    """
    actor = _d(event.get("actor"))
    if actor:
        if _explicit_bot(event):
            return None
        return actor.get("id") or None
    if event.get("type") == "Comment":
        data = _d(event.get("data"))
        return data.get("userId") or _d(data.get("user")).get("id") or None
    return None


async def _context_allowed(event: dict, ctx: RouterContext) -> bool:
    """Spec §7.3: explicit bots are exempt; everyone else must be allowlisted."""
    if _explicit_bot(event):
        return True
    actor_id = _human_actor_id(event)
    return bool(actor_id) and await ctx.allowed(actor_id)


def _scalar(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    return str(value)


# updatedFrom keys that are bookkeeping, not meaningful changes.
_NOISE_FIELDS = frozenset({
    "updatedAt", "sortOrder", "subscriberIds", "startedAt", "reactionData",
    "descriptionData", "prioritySortOrder", "subIssueSortOrder", "previousIdentifiers",
    "activitySummary", "aiAnalysis", "lastAppliedTemplateId", "contentData",
    "bodyData", "priorityLabel", "slugId", "documentContentId",
})


def _is_noise(key: str) -> bool:
    return (
        key in _NOISE_FIELDS
        or key.endswith("Order")
        or key.endswith("At")  # timestamps: the state / archive change carries the meaning
        or key.endswith("History")
    )


# Id-valued keys the change collectors turn into names themselves.
_HANDLED_ID_FIELDS = frozenset({"stateId", "labelIds", "delegateId", "projectId", "statusId",
                                "assigneeId"})


def _is_raw_id(key: str) -> bool:
    """Raw-id keys (``cycleId``, ``lastUpdateId``, ...) carry no readable change."""
    return key not in _HANDLED_ID_FIELDS and (key.endswith("Id") or key.endswith("Ids"))


_PRIORITY = {0: "No priority", 1: "Urgent", 2: "High", 3: "Medium", 4: "Low"}


def _priority_name(value: Any) -> str | None:
    if value is None:
        return None
    return _PRIORITY.get(value) if isinstance(value, int) else str(value)


# ---------------------------------------------------------------- Issue


async def _issue(event: dict, ctx: RouterContext) -> list[Decision]:
    store = ctx.store
    data = _d(event.get("data"))
    issue_id = data.get("id")
    if not issue_id:
        return [Ignore("issue event without id")]
    state = _d(data.get("state"))
    if state.get("id") and state.get("name"):
        store.cache_state(state["id"], state["name"])
    for label in data.get("labels") or []:
        label = _d(label)
        if label.get("id") and label.get("name"):
            store.cache_label(label["id"], label["name"])
    ticket = store.upsert_ticket(
        issue_id,
        identifier=data.get("identifier"),
        team_id=data.get("teamId"),
        project_id=data.get("projectId"),
        state_type=state.get("type"),
    )
    updated_from = _d(event.get("updatedFrom"))
    if "projectId" in data and data["projectId"] is None and "projectId" in updated_from:
        store.clear_project(issue_id)  # moved out of its project
    # Echo filter only after the caches above: an edit by the app itself must
    # still refresh state/project/labels (spec §7.2).
    if _is_echo(event, ctx.app_user_id):
        return [Ignore("echo")]

    if event.get("action") != "update":
        # create (even one already delegated to us, R20) / remove: caches only.
        return []
    if "delegateId" in updated_from:
        # Delegation transitions are turn/lifecycle triggers (Task 7); the
        # other fields of the same edit are covered by the delegation snapshot.
        return await _delegate_change(
            ctx, event, ticket, updated_from.get("delegateId"), data.get("delegateId"),
            state.get("type"),
        )
    if ticket.mode != "delegated":
        return [Ignore("not delegated")] if _issue_changes(store, event) else []
    if not await _context_allowed(event, ctx):
        return [Ignore("denied actor")]
    items = [
        ContextItem(issue_id=issue_id, kind="issue", field=f, old=o, new=n,
                    actor=_actor_name(event), at=_at(event))
        for f, o, n in _issue_changes(store, event)
    ]
    return [AddContext(tuple(items))] if items else []


def _issue_changes(store: Store, event: dict) -> list[tuple[str, str | None, str | None]]:
    """``(field, old, new)`` for each meaningful change of an Issue update."""
    data = _d(event.get("data"))
    updated_from = _d(event.get("updatedFrom"))
    out: list[tuple[str, str | None, str | None]] = []
    for key, old in updated_from.items():
        if key == "delegateId" or _is_noise(key) or _is_raw_id(key):
            continue
        if key == "labelIds":
            diff = _label_diff(store, old or [], data)
            if diff:
                out.append(("labels", None, diff))
        elif key == "stateId":
            old_name = (store.state_name(old) if old else None) or "(previous)"
            out.append(("state", old_name, _d(data.get("state")).get("name")))
        elif key == "description":
            out.append(("description", None, _snippet(data.get("description"))))
        elif key == "priority":
            out.append(("priority", _priority_name(old),
                        data.get("priorityLabel") or _priority_name(data.get("priority"))))
        elif key == "assigneeId":
            new = _d(data.get("assignee")).get("name") if data.get("assigneeId") else None
            out.append(("assignee", None, new or "(unassigned)"))
        elif key == "projectId":
            new = _d(data.get("project")).get("name") if data.get("projectId") else None
            out.append(("project", None, new or "(none)"))
        elif not isinstance(old, (dict, list)) and not isinstance(data.get(key), (dict, list)):
            out.append((key, _scalar(old), _scalar(data.get(key))))
    return out


def _label_diff(store: Store, old_ids: list, data: dict) -> str:
    names = {
        _d(lb).get("id"): _d(lb).get("name") for lb in data.get("labels") or []
    }
    new_ids = list(data.get("labelIds") or [i for i in names if i])
    parts = [
        f"+{names.get(i) or store.label_name(i) or '(label)'}"
        for i in new_ids if i not in old_ids
    ]
    parts += [
        f"-{store.label_name(i) or '(removed label)'}"
        for i in old_ids if i not in new_ids
    ]
    return ", ".join(parts)


async def _delegate_change(
    ctx: RouterContext,
    event: dict,
    ticket: Ticket,
    old: str | None,
    new: str | None,
    state_type: str | None,
) -> list[Decision]:
    me = ctx.app_user_id
    issue_id = ticket.issue_id
    if new == me and old != me:  # §6.2.2
        if ticket.mode == "delegated":
            # The delegation `created` arrived first and already started the turn.
            return [Ignore("already delegated")]
        # Spec §7.3: a delegation is a turn trigger, so the delegator must be a
        # known, allowed human. A bot/automation or a denied user never starts
        # the agent via this path (no SetMode, no await). Note: an automation
        # delegating via a Linear triage rule therefore does not start the agent
        # here; Linear's own `created` event for such a delegation still goes
        # through the created path's access check on `creatorId`.
        # Strict (fail-closed): only an explicit ``user`` actor qualifies.
        actor = _d(event.get("actor"))
        actor_id = actor.get("id") if actor.get("type") == "user" else None
        if not actor_id or _explicit_bot(event) or not await ctx.allowed(actor_id):
            return [Ignore("denied delegator")]
        parent = await _task_parent(ctx, issue_id, _d(event.get("data")).get("title"))
        if parent:  # RET-107: only the reply, if Linear's `created` never comes
            return [AwaitDelegation(issue_id, DELEGATION_WAIT_S, decline=task_ticket_text(parent))]
        gen = _delegation_generation(ticket, state_type or ticket.state_type)
        return [SetMode(issue_id, "delegated", gen), AwaitDelegation(issue_id, DELEGATION_WAIT_S)]
    if old == me and new != me:  # §6.4 un-delegated
        # RET-308 §5.2: only sessions with a turn in flight or queued are stopped, and QUIETLY
        # (R21). Linear dismisses them and sends its own stop signal ~0.9 s later (live test
        # 2026-12-16); only an activity posted after that signal ends `stopping`, so the
        # signal's Stop path gets the one "Stopped.".
        interrupts: list[Decision] = [
            Interrupt(s.agent_session_id, only_if_busy=True, quiet=True)
            for s in ctx.store.sessions_for_issue(issue_id)
        ]
        return interrupts + [SetMode(issue_id, "untouched", ticket.generation)]
    return []


# --------------------------------------------------------------- Comment


def _mentions_app(body: str, ctx: RouterContext) -> bool:
    """R18: the comment @mentions the app (Linear also sends a `created` for it)."""
    if ctx.app_user_id and ctx.app_user_id in body:
        return True
    handle = (ctx.app_user_handle or "").strip().lstrip("@")
    if not handle:
        return False
    h = re.escape(handle)
    if re.search(rf"(?<![\w@.-])@{h}(?![\w-])", body, re.IGNORECASE):
        return True
    return re.search(rf"linear\.app/[^\s/]+/profiles/{h}(?![\w-])", body, re.IGNORECASE) is not None


async def _comment(event: dict, ctx: RouterContext) -> list[Decision]:
    if event.get("action") != "create":
        return [Ignore(f"comment {event.get('action')}")]
    store = ctx.store
    data = _d(event.get("data"))
    issue_id = data.get("issueId") or _d(data.get("issue")).get("id")
    comment_id = data.get("id")
    if not issue_id and comment_id and data.get("documentContentId"):
        return await _document_comment(event, ctx)
    if not issue_id or not comment_id:
        return [Ignore("comment not on an issue")]
    body = data.get("body") or ""
    if _mentions_app(body, ctx):
        return [Ignore("mention comment")]
    issue = _d(data.get("issue"))
    ticket = store.upsert_ticket(
        issue_id, identifier=issue.get("identifier"),
        team_id=issue.get("teamId") or _d(issue.get("team")).get("id"),
    )
    if ticket.mode != "delegated":
        return [Ignore("not delegated")]
    parent_id = data.get("parentId") or _d(data.get("parent")).get("id")
    if parent_id and store.is_session_root(parent_id):
        # Review Focus 2: already delivered as the session's `prompted`.
        return [Ignore("session thread")]

    bot = _explicit_bot(event)
    actor_id = _human_actor_id(event)
    if not bot and not (actor_id and await ctx.allowed(actor_id)):
        return [Ignore("denied actor")]
    # RET-108 (§7.4): only the agent's own threads drive it. A plain comment, top-level
    # or a reply outside a session thread, is context for the next turn; an explicit
    # @mention reaches the agent through Linear's own mention session (§6.2 (3)).
    return [AddContext((ContextItem(
        issue_id=issue_id, kind="comment", field="reply" if parent_id else "comment",
        old=None, new=_snippet(body), actor=_comment_author(event), at=_at(event),
    ),))]


def _comment_author(event: dict) -> str:
    """A comment's author name: the user, else the bot actor, else the event actor."""
    data = _d(event.get("data"))
    bot_name = _d(data.get("botActor")).get("name")
    return _d(data.get("user")).get("name") or bot_name or _actor_name(event)


# ------------------------------------------------------- Document comment

# RET-310 §8: payload shapes logged in full once per process ("first payload" logging).
_PAYLOADS_LOGGED: set[str] = set()


def _log_document_event(shape: str, event: dict, doc_id: str | None,
                        targets: list[str]) -> None:
    """The first ``shape`` event per process in full (capped), later ones as one line."""
    if shape not in _PAYLOADS_LOGGED:
        _PAYLOADS_LOGGED.add(shape)
        log.info("linear: first %s event; document %s, targets %s; payload=%s",
                 shape.replace("_", " "), doc_id, targets,
                 json.dumps(event, default=str)[:PAYLOAD_LOG_CAP])
        return
    log.info("linear: %s on document %s (%s); targets %s",
             shape.replace("_", " "), doc_id, event.get("action"), targets)


def document_targets(store: Store, doc_id: str, issue_id: str | None) -> list[str]:
    """R1 (spec §3): the document's issue, then the ticket recorded as its creator
    (``created_documents``), each only if delegated; de-duplicated, in that order."""
    out: list[str] = []
    for cand in (issue_id, store.document_owner(doc_id)):
        if not cand or cand in out:
            continue
        ticket = store.ticket(cand)
        if ticket is not None and ticket.mode == "delegated":
            out.append(cand)
    return out


def _payload_document(data: dict) -> dict | None:
    """Ruling R1: the payload's ``documentContent.document``, only with ``id``, ``title``,
    ``slugId`` and an ``issue`` / ``issueId`` key (null allowed); else None (look it up)."""
    content = _d(data.get("documentContent"))
    doc = _d(content.get("document"))
    if not (doc.get("id") and doc.get("title") and doc.get("slugId")):
        return None
    if "issue" not in doc and "issueId" not in doc:
        return None
    issue = _d(doc.get("issue"))
    return {"id": doc["id"], "title": doc["title"], "url": doc.get("url"),
            "slug_id": doc["slugId"], "content_id": content.get("id"),
            "issue_id": issue.get("id") or doc.get("issueId"),
            "identifier": issue.get("identifier")}


async def _comment_document(data: dict, ctx: RouterContext) -> dict | None:
    """The comment's document (spec §1.1): from the payload, else ``ctx.document_of``.
    A lookup failure is an unknown document (Review Focus 1)."""
    doc = _payload_document(data)
    if doc is not None or ctx.document_of is None:
        return doc
    try:
        doc = await ctx.document_of(data["id"])
    except Exception as exc:  # noqa: BLE001 - never echo exception text
        log.warning("linear: document lookup for comment %s failed: %s",
                    data["id"], type(exc).__name__)
        return None
    return doc if isinstance(doc, dict) and doc.get("id") else None


def document_ack_text(identifiers: list[str]) -> str:
    """The mention ack (M-A): who picks the comment up, or how to reach the agent."""
    if not identifiers:
        return "I work from tickets: delegate one to me or @mention me on an issue."
    verb = "picks" if len(identifiers) == 1 else "pick"
    return f"Noted. {', '.join(identifiers)} {verb} this up on its next turn."


async def _document_comment(event: dict, ctx: RouterContext) -> list[Decision]:
    """Spec §1: a comment in a document thread is digest context for the R1 targets; a
    mention from an allowed human also gets one fixed reply in its thread (M-A)."""
    store = ctx.store
    data = _d(event.get("data"))
    comment_id = data["id"]
    doc = await _comment_document(data, ctx)
    targets = document_targets(store, doc["id"], doc.get("issue_id")) if doc else []
    _log_document_event("document_comment", event, doc["id"] if doc else None, targets)
    if doc is None:
        return [Ignore("document comment: document unknown")]

    bot = _explicit_bot(event)
    actor_id = _human_actor_id(event)
    if not bot and not (actor_id and await ctx.allowed(actor_id)):
        return [Ignore("denied actor")]

    body = data.get("body") or ""
    parent_id = data.get("parentId") or _d(data.get("parent")).get("id")
    mention = _mentions_app(body, ctx)
    field = "mention" if mention else "reply" if parent_id else "comment"
    quoted = data.get("quotedText")
    ref = f"{comment_id} on {doc.get('slug_id') or doc['id']}"
    out: list[Decision] = []
    if targets:
        actor, at = _comment_author(event), _at(event)
        out.append(AddContext(tuple(
            ContextItem(issue_id=t, kind="document", field=field,
                        old=_snippet(quoted) if quoted else None, new=_snippet(body),
                        actor=actor, at=at, document=doc.get("title") or "", ref=ref)
            for t in targets
        )))
    else:
        out.append(Ignore("document not routed"))
    content_id = data.get("documentContentId") or doc.get("content_id")
    if mention and not bot and content_id:
        idents = []
        for t in targets:
            ticket = store.ticket(t)
            ident = ticket.identifier if ticket is not None else None
            if not ident and t == doc.get("issue_id"):
                ident = doc.get("identifier")
            idents.append(ident or t)
        out.append(DocReply(content_id, parent_id or comment_id, document_ack_text(idents)))
    return out


# ------------------------------------------------------- Document events


def _document_changes(event: dict) -> list[tuple[str, str | None, str | None]]:
    """``(field, old, new)`` per meaningful change of a ``Document`` event (spec §2).

    Only ``content``/``contentData``, ``title``, ``trashed`` and ``archivedAt`` of an
    update's ``updatedFrom`` count; ordering, icon, colour and timestamps do not.
    """
    data = _d(event.get("data"))
    action = event.get("action")
    if action == "create":
        return [("new", None, _scalar(data.get("title")))]
    if action == "remove":
        return [("deleted", None, None)]
    updated_from = _d(event.get("updatedFrom"))
    out: list[tuple[str, str | None, str | None]] = []
    if "content" in updated_from or "contentData" in updated_from:
        out.append(("edited", None, None))
    if "title" in updated_from:
        out.append(("title", _scalar(updated_from["title"]), _scalar(data.get("title"))))
    trashed = ("trashed" in updated_from and data.get("trashed") is True
               and updated_from["trashed"] is not True)
    archived = ("archivedAt" in updated_from and bool(data.get("archivedAt"))
                and not updated_from["archivedAt"])
    if trashed or archived:
        out.append(("deleted", None, None))
    return out


async def _document(event: dict, ctx: RouterContext) -> list[Decision]:
    """Spec §2: a human's edit, rename, create or delete of a document is digest
    context for its R1 targets (§3)."""
    data = _d(event.get("data"))
    doc_id = data.get("id")
    issue_id = data.get("issueId") or _d(data.get("issue")).get("id")
    targets = document_targets(ctx.store, doc_id, issue_id) if doc_id else []
    _log_document_event("document", event, doc_id, targets)
    action = event.get("action")
    if action not in ("create", "update", "remove"):
        return [Ignore(f"document {action}")]
    if not doc_id:
        return [Ignore("document event without id")]
    changes = _document_changes(event)
    if not changes:
        return [Ignore("no meaningful document change")]
    if not targets:
        return [Ignore("document not routed")]
    if not await _context_allowed(event, ctx):
        return [Ignore("denied actor")]
    actor, at, title = _actor_name(event), _at(event), data.get("title") or ""
    return [AddContext(tuple(
        ContextItem(issue_id=t, kind="document", field=f, old=o, new=n,
                    actor=actor, at=at, document=title)
        for t in targets for f, o, n in changes
    ))]


# ------------------------------------------------------------ Attachment


async def _attachment(event: dict, ctx: RouterContext) -> list[Decision]:
    if event.get("action") not in ("create", "update"):
        return [Ignore(f"attachment {event.get('action')}")]
    data = _d(event.get("data"))
    issue_id = data.get("issueId")
    ticket = ctx.store.ticket(issue_id) if issue_id else None
    if ticket is None or ticket.mode != "delegated":
        return [Ignore("not delegated")]
    if not await _context_allowed(event, ctx):
        return [Ignore("denied actor")]
    link = " ".join(x for x in (data.get("title"), data.get("url")) if x)
    out: list[Decision] = [AddContext((ContextItem(
        issue_id=issue_id, kind="attachment", field="link", old=None, new=link,
        actor=_actor_name(event), at=_at(event),
    ),))]
    url = data.get("url")
    if (event.get("action") == "create" and isinstance(url, str) and issue_id
            and GITHUB_PR_RE.match(url)):
        out.append(LinkPR(issue_id, url))  # RET-308 §3.2: the PR goes on the session too
    return out


# --------------------------------------------------------------- Project


def _project_changes(event: dict) -> list[tuple[str, str | None, str | None]]:
    data = _d(event.get("data"))
    updated_from = _d(event.get("updatedFrom"))
    out: list[tuple[str, str | None, str | None]] = []
    for key, old in updated_from.items():
        if _is_noise(key) or _is_raw_id(key) or key in ("labelIds", "teamIds", "memberIds"):
            continue
        if key == "health" and "lastUpdateId" in updated_from:
            continue  # a status post: its ProjectUpdate event carries it
        if key == "statusId":
            out.append(("status", None, _d(data.get("status")).get("name")))
        elif key in ("description", "content"):
            out.append((key, None, _snippet(data.get(key))))
        elif key == "priority":
            out.append(("priority", _priority_name(old), _priority_name(data.get("priority"))))
        elif not isinstance(old, (dict, list)) and not isinstance(data.get(key), (dict, list)):
            out.append((key, _scalar(old), _scalar(data.get(key))))
    return out


async def _fan_out(
    event: dict, ctx: RouterContext, project_id: str | None, project_name: str | None,
    changes: list[tuple[str, str | None, str | None]],
) -> list[Decision]:
    issues = ctx.store.delegated_in_project(project_id) if project_id else []
    if not issues:
        return [Ignore("no delegated tickets in project")]
    if not changes:
        return [Ignore("no meaningful project change")]
    if not await _context_allowed(event, ctx):
        return [Ignore("denied actor")]
    actor, at = _actor_name(event), _at(event)
    return [AddContext(tuple(
        ContextItem(issue_id=i, kind="project", field=f, old=o, new=n,
                    actor=actor, at=at, project=project_name)
        for i in issues for f, o, n in changes
    ))]


async def _project(event: dict, ctx: RouterContext) -> list[Decision]:
    if event.get("action") != "update":
        return [Ignore(f"project {event.get('action')}")]
    data = _d(event.get("data"))
    return await _fan_out(event, ctx, data.get("id"), data.get("name"),
                          _project_changes(event))


async def _project_update(event: dict, ctx: RouterContext) -> list[Decision]:
    """A project status post (``ProjectUpdate``)."""
    if event.get("action") not in ("create", "update"):
        return [Ignore(f"project update {event.get('action')}")]
    data = _d(event.get("data"))
    project = _d(data.get("project"))
    return await _fan_out(event, ctx, project.get("id") or data.get("projectId"),
                          project.get("name"),
                          [("status post", None, _snippet(data.get("body") or ""))])


# ------------------------------------------------------------- app-level


async def _oauth_app(event: dict, ctx: RouterContext) -> list[Decision]:
    if event.get("action") == "revoked":
        return [Fatal("oauth app revoked")]
    return [Ignore(f"oauth app {event.get('action')}")]


async def _log_only(event: dict, ctx: RouterContext) -> list[Decision]:
    return [Ignore(f"{event.get('type')} ignored")]


_Handler = Callable[[dict, RouterContext], Awaitable[list[Decision]]]


def _echo_filtered(handler: _Handler) -> _Handler:
    """Spec §7.2: drop data-change events authored by the app user itself."""

    async def wrapped(event: dict, ctx: RouterContext) -> list[Decision]:
        if _is_echo(event, ctx.app_user_id):
            return [Ignore("echo")]
        return await handler(event, ctx)

    return wrapped


_HANDLERS: dict[str, _Handler] = {
    "AgentSessionEvent": _agent_session_event,
    "Issue": _issue,  # echo-filtered inside, after the cache refresh
    "Comment": _echo_filtered(_comment),
    "Attachment": _echo_filtered(_attachment),
    "Project": _echo_filtered(_project),
    "ProjectUpdate": _echo_filtered(_project_update),
    "Document": _echo_filtered(_document),
    "OAuthApp": _oauth_app,
    "AppUserNotification": _log_only,
    "PermissionChange": _log_only,
}

__all__ = ["ACK_TEXT", "RouterContext", "document_targets", "message_id", "route",
           "ticket_chat_id", "turn_header"]
