"""Plain data models shared by the Linear channel.

Pure dataclasses only — no Hermes imports, so this module is importable
(and testable) without Hermes installed.

``Decision`` values are produced by the webhook router and consumed by the
adapter; each one describes a single action to take for an incoming event.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Union

if TYPE_CHECKING:  # uploads imports Hermes; this module must not
    from .uploads import Upload


@dataclass(frozen=True)
class ContextItem:
    """One change on a ticket (or its project) the agent should be told about."""

    issue_id: str
    kind: str
    field: str
    old: str | None
    new: str | None
    actor: str
    at: str
    project: str | None = None
    document: str | None = None  # kind="document": the document's title
    ref: str | None = None       # kind="document" comments: "<comment id> on <slug id>"


# ---------------------------------------------------------------- decisions


@dataclass(frozen=True)
class StartTurn:
    """Start an agent turn for a Linear agent session activity."""

    agent_session_id: str
    activity_id: str
    issue_id: str | None  # RET-309: None for a chat (an agent session with no issue)
    chat_id: str
    thread_id: str | None
    user_id: str
    user_name: str
    text: str
    first_turn: bool
    ack: str
    # RET-311 §1.1: the files the message carries (``uploads.Upload``), fetched at hand-off.
    uploads: tuple[Upload, ...] = ()


@dataclass(frozen=True)
class AddContext:
    """Queue ticket changes to be shown to the agent on its next turn."""

    items: tuple[ContextItem, ...]


@dataclass(frozen=True)
class ResolveControl:
    """Answer a pending approval / clarify request from a Linear reply."""

    agent_session_id: str
    request_id: str
    kind: str
    actor_id: str
    answer: str
    state: str = "live"  # the row's state: "live" (a Hermes waiter) or "pending"
    user_name: str | None = None  # the replying user (the answer turn's header)
    activity_id: str = ""  # the prompted activity (the answer turn's message id)


@dataclass(frozen=True)
class Interrupt:
    """Stop the running turn of an agent session, like Linear's Stop (one "Stopped.").

    ``only_if_busy``: un-delegation; skipped when the session has nothing in flight or
    queued (the adapter checks the engine, the router can't).
    ``quiet`` (R21): un-delegation; the turn stops but nothing is posted. Linear's own stop
    signal follows (~0.9 s, live test 2026-12-16) and that one gets the "Stopped.".
    """

    agent_session_id: str
    only_if_busy: bool = False
    quiet: bool = False


@dataclass(frozen=True)
class Refuse:
    """Reply on the agent session without running the agent."""

    agent_session_id: str
    text: str


@dataclass(frozen=True)
class Reply:
    """Post one response on the agent session without running the agent (RET-107)."""

    agent_session_id: str
    issue_id: str
    text: str


@dataclass(frozen=True)
class DocReply:
    """Post ``text`` as a reply in a document comment thread (RET-310 §1.5, the mention ack).

    ``parent_id`` is the thread's top-level comment. Best effort: a failure changes nothing.
    """

    content_id: str
    parent_id: str
    text: str


@dataclass(frozen=True)
class SetMode:
    """Change the ticket's working mode (e.g. delegated vs mention-only)."""

    issue_id: str
    mode: str
    generation: int


@dataclass(frozen=True)
class SetTitle:
    """Set the agent session's Workbench title once (RET-308 §2); never blocks the turn."""

    agent_session_id: str
    text: str


@dataclass(frozen=True)
class LinkPR:
    """Link a GitHub PR attached to ``issue_id`` on the ticket's newest delegation session,
    and rebuild that session's plan if it is a superpowers session (RET-308 §3.2)."""

    issue_id: str
    url: str


@dataclass(frozen=True)
class AwaitDelegation:
    """Wait up to ``deadline_s`` seconds for a delegation session to arrive.

    With ``decline``, expiry posts that text on the app session instead of starting a turn.
    """

    issue_id: str
    deadline_s: float
    decline: str | None = None


@dataclass(frozen=True)
class Fatal:
    """Unrecoverable condition; the adapter should report and stop."""

    reason: str


@dataclass(frozen=True)
class Ignore:
    """Event intentionally dropped (duplicate, irrelevant, self-authored...)."""

    reason: str


Decision = Union[
    StartTurn,
    AddContext,
    ResolveControl,
    Interrupt,
    Refuse,
    Reply,
    DocReply,
    SetMode,
    SetTitle,
    LinkPR,
    AwaitDelegation,
    Fatal,
    Ignore,
]

__all__ = [
    "AddContext",
    "AwaitDelegation",
    "ContextItem",
    "Decision",
    "DocReply",
    "Fatal",
    "Ignore",
    "Interrupt",
    "LinkPR",
    "Refuse",
    "Reply",
    "ResolveControl",
    "SetMode",
    "SetTitle",
    "StartTurn",
]
