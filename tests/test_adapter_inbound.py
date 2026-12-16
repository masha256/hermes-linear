"""LinearAdapter inbound path and turns (Task 11).

The gateway is faked: ``adapter.handle_message`` is replaced by a recorder and
tests signal turn completion by calling ``adapter.on_processing_complete``.
Linear is a Python fake client; the store is in-memory; the listener is a fake
except in the one real-bind connect test (port 0).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import logging
import os
import tempfile
import time

# Keep any Hermes runtime-status writes away from a real profile.
os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="hl-adapter-test-home-")

import aiohttp  # noqa: E402
import pytest  # noqa: E402

from conftest import load_fixture  # noqa: E402
from gateway.config import Platform, PlatformConfig  # noqa: E402
from gateway.platform_registry import PlatformEntry, platform_registry  # noqa: E402
from gateway.platforms.base import BasePlatformAdapter  # noqa: E402
from gateway.platforms.event import ProcessingOutcome  # noqa: E402
from gateway.session import build_session_key  # noqa: E402  (test-only, not public API)

platform_registry.register(PlatformEntry(
    name="linear", label="Linear", adapter_factory=lambda c: None, check_fn=lambda: True))

from hermes_linear import listener as listener_mod  # noqa: E402
from hermes_linear import sessions_open as sessions_open_mod  # noqa: E402
from hermes_linear.access import REFUSAL_TEXT  # noqa: E402
from hermes_linear.adapter import ADAPTERS, QUEUED_ACK, LinearAdapter  # noqa: E402
from hermes_linear.models import AwaitDelegation, ContextItem  # noqa: E402
from hermes_linear.settings import Settings  # noqa: E402
from hermes_linear.store import Store  # noqa: E402

APP = "00000000-0000-4000-8000-000000000001"
HUMAN = "00000000-0000-4000-8000-000000000006"

DELEGATION = load_fixture("agent_created_delegation")
MENTION = load_fixture("agent_created_mention")
PROMPTED = load_fixture("agent_prompted_reply")
ISSUE_DELEGATED = load_fixture("issue_update_delegated")
COMMENT_PLAIN = load_fixture("comment_create_toplevel_plain")

D_ISSUE = DELEGATION["agentSession"]["issueId"]
D_SID = DELEGATION["agentSession"]["id"]
D_ACT = DELEGATION["agentActivity"]["id"]
M_ISSUE = MENTION["agentSession"]["issueId"]
M_SID = MENTION["agentSession"]["id"]
TEAM = "00000000-0000-4000-8000-000000000007"


# ----------------------------------------------------------------- fakes


class FakeClient:
    def __init__(self, order: list):
        self.order = order
        self.activities: list[tuple] = []
        self.calls: list[tuple] = []
        self.fail_activity = False
        self.snapshot_fails = False
        self.state_type = "unstarted"
        self.app_sessions: list[dict] = []
        self.user_emails: dict[str, str] = {}
        self.closed = False
        self.activity_delay: dict[str, float] = {}  # agent session id -> seconds
        self.snapshot_delay = 0.0
        self.issues: dict[str, dict] = {}  # issue_get by id (task sub-ticket guard)
        self.fail_update = False  # update_session raises (RET-308 session title)
        self.update_delay = 0.0  # update_session hangs this long (RET-308 title bound)
        self.updates_done: list[tuple] = []  # update_session calls that completed
        self.links: list[tuple] = []  # update_session(added_external_urls=...) (RET-308 §3)
        # RET-309 §5 chat context: agent session id -> {"context", "sourceMetadata"}.
        self.session_contexts: dict[str, dict] = {}
        self.context_error: Exception | None = None  # session_context raises this
        self.context_delay = 0.0  # session_context hangs this long
        self.issue_briefs: dict[str, dict] = {}
        self.project_briefs: dict[str, dict] = {}
        self.documents: dict[str, dict] = {}  # RET-343: comment_document by comment id
        self.doc_reply_error: Exception | None = None  # comment_create_on_document raises

    async def session_context(self, sid):
        self.calls.append(("session_context", sid))
        if self.context_delay:
            await asyncio.sleep(self.context_delay)
        if self.context_error is not None:
            raise self.context_error
        return copy.deepcopy(self.session_contexts.get(
            sid, {"context": [], "sourceMetadata": None}))

    async def issues_brief(self, ids):
        self.calls.append(("issues_brief", list(ids)))
        return {i: copy.deepcopy(self.issue_briefs[i]) for i in ids if i in self.issue_briefs}

    async def projects_brief(self, ids):
        self.calls.append(("projects_brief", list(ids)))
        return {i: copy.deepcopy(self.project_briefs[i]) for i in ids if i in self.project_briefs}

    async def update_session(self, sid, *, plan=None, external_urls=None,
                             added_external_urls=None, summary=None):
        if added_external_urls is not None:
            self.links.append((sid, added_external_urls))
        self.calls.append(("update_session", sid, summary))
        self.order.append(("update_session", sid, summary))
        if self.fail_update:
            raise RuntimeError("secret detail")
        if self.update_delay:
            await asyncio.sleep(self.update_delay)
        self.updates_done.append((sid, summary))

    async def issue_get(self, issue_id):
        self.calls.append(("issue_get", issue_id))
        if issue_id not in self.issues:
            raise RuntimeError("no such issue")
        return copy.deepcopy(self.issues[issue_id])

    async def token(self):
        return "tok"

    async def viewer(self):
        return {"id": APP, "name": "Hermes Test", "displayName": "hermestest"}

    async def viewer_id(self):
        return APP

    async def user(self, user_id):
        self.calls.append(("user", user_id))
        return self.user_emails.get(user_id, ""), "Someone"

    async def create_activity(self, sid, content, *, ephemeral=False, signal=None,
                              signal_metadata=None):
        if self.fail_activity:
            raise RuntimeError("linear down")
        delay = self.activity_delay.pop(sid, 0.0)
        if delay:
            await asyncio.sleep(delay)
        self.activities.append((sid, content, ephemeral, signal, signal_metadata))
        self.order.append(("activity", content["type"], content.get("body")))
        return f"act-{len(self.activities)}"

    async def create_session_on_issue(self, issue_id):
        self.calls.append(("create_session_on_issue", issue_id))
        return "sess-issue"

    async def app_sessions_on_issue(self, issue_id):
        self.calls.append(("app_sessions_on_issue", issue_id))
        return list(self.app_sessions)

    async def issue_snapshot(self, issue_id):
        self.calls.append(("issue_snapshot", issue_id))
        if self.snapshot_delay:
            await asyncio.sleep(self.snapshot_delay)
        if self.snapshot_fails:
            raise RuntimeError("snapshot down")
        return {
            "identifier": "RET-62", "title": "Second test ticket",
            "state": {"name": "Todo", "type": self.state_type},
            "labels": ["Feature", "Bug"], "assignee": "Test User",
            "project": {"name": "Valkyrie", "id": "p1"}, "team": {"id": TEAM},
            "description": "x" * 5000,
        }

    async def move_to_first_started(self, issue_id, team_id):
        self.calls.append(("move_to_first_started", issue_id, team_id))
        return True

    # RET-343: document comments.
    async def comment_document(self, comment_id):
        self.calls.append(("comment_document", comment_id))
        doc = self.documents.get(comment_id)
        return copy.deepcopy(doc) if doc is not None else None

    async def comment_create_on_document(self, content_id, body, parent_id):
        self.calls.append(("comment_create_on_document", content_id, body, parent_id))
        if self.doc_reply_error is not None:
            raise self.doc_reply_error
        return "doc-reply-1"

    async def close(self):
        self.closed = True


class FakeListener:
    def __init__(self, start_error=None):
        self.start_error = start_error
        self.endpoints: dict = {}
        self.unregistered: list[str] = []

    def register(self, ep):
        self.endpoints[ep.profile] = ep

    def unregister(self, profile, endpoint=None):
        if endpoint is None or self.endpoints.get(profile) is endpoint:
            self.endpoints.pop(profile, None)
        self.unregistered.append(profile)

    async def wait_idle(self):
        return None

    @property
    def running(self):
        return self.start_error is None and bool(self.endpoints)


def make_settings(**kw) -> Settings:
    base = dict(
        client_id="cid", client_secret="cs", webhook_secret="ws",
        allowed_users=frozenset(), allow_all_users=True, auto_start=True,
        session_url="", listener_host="127.0.0.1", listener_port=0,
    )
    base.update(kw)
    return Settings(**base)


class Gateway:
    """Fake gateway: records handed-off events; can be told to raise.

    Like the base ``handle_message``, it admits a turn (``on_processing_start``)
    unless ``admit`` is False (the base dropped the event); ``/stop`` takes the
    busy bypass path, which fires no processing hooks.
    """

    def __init__(self, order: list):
        self.order = order
        self.events: list = []
        self.raise_next = False
        self.admit = True
        self.adapter = None

    async def __call__(self, event):
        self.order.append(("handle", event.text))
        self.events.append(event)
        if self.raise_next:
            self.raise_next = False
            raise RuntimeError("gateway refused")
        if self.admit and event.text != "/stop" and self.adapter is not None:
            await self.adapter.on_processing_start(event)


def _new_adapter(settings=None, listener=None, order=None):
    order = order if order is not None else []
    client = FakeClient(order)
    store = Store.open(":memory:")
    listener = listener or FakeListener()
    a = LinearAdapter(PlatformConfig(enabled=True), settings=settings or make_settings(),
                      client=client, store=store, listener=listener)
    a._write_runtime_status_safe = lambda *args, **kw: None
    gw = Gateway(order)
    gw.adapter = a
    a.handle_message = gw
    a.delegation_wait_s = 0.05
    return a, client, gw, store, listener, order


@pytest.fixture
async def env():
    a, client, gw, store, listener, order = _new_adapter()
    assert await a.connect()
    yield a, client, gw, store, order
    await a.disconnect()


async def deliver(a, *events):
    for ev in events:
        a.deliver(copy.deepcopy(ev))
    await a.wait_idle()


async def complete(a, event, outcome=ProcessingOutcome.SUCCESS):
    # The base runs the hook inside the turn's own background task.
    await asyncio.create_task(a.on_processing_complete(event, outcome))
    await a.wait_idle()


def prompted(sid, issue, body, activity_id, *, mention=False, signal=None):
    ev = copy.deepcopy(PROMPTED)
    ev["agentSession"]["id"] = sid
    ev["agentSession"]["issueId"] = issue
    ev["agentSession"]["issue"]["id"] = issue
    if not mention:
        ev["agentSession"]["sourceMetadata"] = None
    ev["agentActivity"]["id"] = activity_id
    ev["agentActivity"]["agentSessionId"] = sid
    ev["agentActivity"]["content"]["body"] = body
    ev["agentActivity"]["signal"] = signal
    return ev


def thoughts(client):
    return [(sid, c["body"], eph) for sid, c, eph, *_ in client.activities if c["type"] == "thought"]


# ----------------------------------------------------------- class contract


def test_supports_message_editing_false():
    assert LinearAdapter.SUPPORTS_MESSAGE_EDITING is False


def test_delete_message_not_overridden():
    assert LinearAdapter.delete_message is BasePlatformAdapter.delete_message


def test_allow_all_env_prefix():
    assert LinearAdapter.ALLOW_ALL_ENV_PREFIX == "LINEAR"


# ------------------------------------------------------------------ turns


async def test_ack_posted_before_handle_message(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    kinds = [o[0] for o in order if o[0] != "update_session"]  # the title is off-path
    assert kinds[:2] == ["activity", "handle"]
    assert order[0] == ("activity", "thought", "On it")
    sid, content, ephemeral, *_ = client.activities[0]
    assert sid == D_SID and ephemeral is True


async def test_user_text_never_gateway_control(env):
    a, client, gw, store, order = env
    await deliver(a, MENTION)
    await complete(a, gw.events[0])
    await deliver(a, prompted(M_SID, M_ISSUE, "/new", "act-new", mention=True))
    ev = gw.events[-1]
    assert ev.allow_gateway_control is False
    assert ev.get_command() is None
    assert all(e.allow_gateway_control is False for e in gw.events)


async def test_ticket_session_shared_and_keyed_by_generation(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    ev = gw.events[0]
    src = ev.source
    assert src.chat_id == f"{D_ISSUE}:1"
    assert src.thread_id is None
    assert src.chat_type == "dm"
    assert ev.message_id == f"{D_SID}:{D_ACT}"
    assert src.message_id == ev.message_id  # binds HERMES_SESSION_MESSAGE_ID (Q2)
    assert build_session_key(src) == f"agent:main:linear:dm:{D_ISSUE}:1"
    assert store.turn(ev.message_id).hermes_chat_id == f"{D_ISSUE}:1"


async def test_chat_type_dm_on_all_sources(env):
    a, client, gw, store, order = env
    await deliver(a, MENTION)
    await deliver(a, prompted(M_SID, M_ISSUE, "", "act-stop", mention=True, signal="stop"))
    await deliver(a, DELEGATION)
    assert len(gw.events) == 3  # mention turn, synthesized /stop, delegation turn
    assert {e.source.chat_type for e in gw.events} == {"dm"}
    mention_src = gw.events[0].source
    assert (mention_src.chat_id, mention_src.thread_id) == (M_ISSUE, M_SID)
    assert build_session_key(mention_src) == f"agent:main:linear:dm:{M_ISSUE}:{M_SID}"


async def test_first_turn_snapshot_appended(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    text = gw.events[0].text
    assert "Second test ticket" in text and "Todo" in text and "Feature, Bug" in text
    assert "Valkyrie" in text and "Test User" in text
    assert "x" * 2000 in text and "x" * 2001 not in text


async def test_snapshot_failure_still_starts_turn(env):
    a, client, gw, store, order = env
    client.snapshot_fails = True
    await deliver(a, DELEGATION)
    assert len(gw.events) == 1
    assert "Work on [RET-62]" in gw.events[0].text


async def test_digest_prepended_and_consumed_only_on_success(env):
    a, client, gw, store, order = env
    store.set_mode(D_ISSUE, "delegated", 1)
    store.add_context([ContextItem(D_ISSUE, "issue", "state", "Todo", "In Progress", "Mike", "t")])
    gw.raise_next = True
    await deliver(a, DELEGATION)
    assert gw.events[0].text.startswith("Since your last turn:")
    assert len(store.pending_context(D_ISSUE)) == 1  # handler raised -> items remain
    # Failed admission frees the FIFO; the next turn shows and consumes the digest.
    await deliver(a, prompted(D_SID, D_ISSUE, "again", "act-2"))
    assert len(gw.events) == 2
    assert gw.events[1].text.startswith("Since your last turn:")
    assert "Status: Todo → In Progress (Mike)" in gw.events[1].text
    assert store.pending_context(D_ISSUE) == []


async def test_empty_batch_no_consume(env, monkeypatch):
    a, client, gw, store, order = env
    calls = []
    monkeypatch.setattr(store, "consume_context", lambda *a, **k: calls.append((a, k)))
    await deliver(a, DELEGATION)
    assert len(gw.events) == 1
    assert calls == []
    assert not gw.events[0].text.startswith("Since your last turn:")


async def test_fold_none_with_items_still_consumes(env):
    a, client, gw, store, order = env
    store.set_mode(D_ISSUE, "delegated", 1)
    store.add_context([
        ContextItem(D_ISSUE, "issue", "labels", None, "+Bug", "Mike", "t1"),
        ContextItem(D_ISSUE, "issue", "labels", None, "-Bug", "Mike", "t2"),
    ])
    await deliver(a, DELEGATION)
    assert "Since your last turn:" not in gw.events[0].text
    assert store.pending_context(D_ISSUE) == []


async def test_queued_ack_when_turn_running(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await deliver(a, prompted(D_SID, D_ISSUE, "more", "act-2"))
    assert [t[1] for t in thoughts(client)] == ["On it", QUEUED_ACK]
    assert QUEUED_ACK == "Queued — finishing current work first"
    assert len(gw.events) == 1


async def test_fifo_queues_second_turn_until_complete(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await deliver(a, prompted(D_SID, D_ISSUE, "more", "act-2"))
    second_mid = f"{D_SID}:act-2"
    assert len(gw.events) == 1
    assert store.turn(second_mid) is None  # not recorded while queued
    await asyncio.create_task(a.on_processing_complete(gw.events[0], ProcessingOutcome.FAILURE))
    # Released via call_soon / a task, never inline.
    assert len(gw.events) == 1
    key = (f"{D_ISSUE}:1", None)
    assert a.last_outcome[key] is ProcessingOutcome.FAILURE
    assert key not in a.turns.inflight
    await a.wait_idle()
    assert len(gw.events) == 2
    assert gw.events[1].message_id == second_mid
    assert store.turn(second_mid) is not None
    assert key not in a.last_outcome  # reset when the next turn is recorded


async def test_complete_for_unknown_event_is_ignored(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await deliver(a, prompted(D_SID, D_ISSUE, "more", "act-2"))
    stray = copy.copy(gw.events[0])
    stray.message_id = "someone-else"
    await complete(a, stray)
    assert len(gw.events) == 1


async def test_stop_synthesizes_control_event(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    n_acts = len(client.activities)
    await deliver(a, prompted(D_SID, D_ISSUE, "", "act-stop", signal="stop"))
    assert len(gw.events) == 2
    stop = gw.events[1]
    assert stop.text == "/stop"
    assert stop.allow_gateway_control is True
    assert stop.source.chat_id == gw.events[0].source.chat_id
    assert stop.source.thread_id is None
    assert stop.message_id and stop.message_id != gw.events[0].message_id
    assert stop.message_id in a.stop_message_ids
    assert len(client.activities) == n_acts  # no ack for a stop


async def test_interrupt_without_running_turn_acks_stop(env):
    a, client, gw, store, order = env
    await deliver(a, prompted(D_SID, D_ISSUE, "", "act-stop", signal="stop"))
    assert gw.events == []  # no /stop to the gateway
    assert [(sid, c) for sid, c, *_ in client.activities] == [
        (D_SID, {"type": "response", "body": "Stopped."})]


async def test_interrupt_drops_queued_turns(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await deliver(a, prompted(D_SID, D_ISSUE, "more", "act-2"))
    await deliver(a, prompted(D_SID, D_ISSUE, "", "act-stop", signal="stop"))
    assert gw.events[-1].text == "/stop"
    await complete(a, gw.events[0], ProcessingOutcome.CANCELLED)
    assert [e.text for e in gw.events if e.text != "/stop"] == [gw.events[0].text]


# ------------------------------------- dismissal / un-delegation (RET-308 §5.1, §5.2)


def undelegated_event(issue=D_ISSUE):
    ev = copy.deepcopy(ISSUE_DELEGATED)
    ev["data"]["id"] = issue
    ev["data"].pop("delegateId", None)
    ev["data"].pop("delegate", None)
    ev["updatedFrom"] = {"delegateId": APP}
    return ev


def dismissal(sid=D_SID, issue=D_ISSUE):
    ev = prompted(sid, issue, "", "act-dismiss")
    ev["action"] = "updated"
    ev["agentSession"]["dismissedAt"] = "2026-12-14T10:00:00.000Z"
    return ev


async def test_has_work_inflight_and_queued(env):
    a, client, gw, store, order = env
    assert a.turns.has_work(D_SID) is False
    await deliver(a, DELEGATION)
    assert a.turns.has_work(D_SID) is True  # in flight
    await deliver(a, prompted(D_SID, D_ISSUE, "more", "act-2"))  # queued behind it
    a.turns.inflight.clear()  # only the queued turn is left
    assert a.turns.has_work(D_SID) is True
    a.turns.queues.clear()
    assert a.turns.has_work(D_SID) is False
    assert a.turns.has_work("someone-else") is False


async def test_undelegation_of_idle_session_posts_nothing(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await complete(a, gw.events[0])
    n_events, n_acts = len(gw.events), len(client.activities)
    await deliver(a, undelegated_event())
    assert store.ticket(D_ISSUE).mode == "untouched"
    assert len(gw.events) == n_events  # no /stop
    assert len(client.activities) == n_acts  # no "Stopped."


async def test_undelegation_of_busy_session_stops_quietly(env):
    """Live test (2026-12-16): Linear's own stop signal arrives ~0.9 s after the delegate is
    removed and only an activity posted after it ends ``stopping``. So un-delegation stops
    the run and posts nothing; the stop signal gets the "Stopped." (RET-308 §5.2, R21)."""
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    n = len(client.activities)
    await deliver(a, undelegated_event())
    assert gw.events[-1].text == "/stop"
    await a.send(f"{D_ISSUE}:1", "⚡ Stopped.", reply_to=gw.events[-1].message_id,
                 metadata={"notify": True})
    await complete(a, gw.events[0], ProcessingOutcome.CANCELLED)
    await a.wait_idle()
    assert client.activities[n:] == []
    assert not a.turns.has_work(D_SID)


async def test_dismissal_of_unknown_session_answers_once(env):
    """R20: a dismissal event is a plain stop: no turn, one "Stopped." so Linear can end it."""
    a, client, gw, store, order = env
    await deliver(a, dismissal("never-seen", "issue-never-seen"))
    await a.wait_idle()
    assert gw.events == []
    assert [(s, c) for s, c, *_ in client.activities] == [
        ("never-seen", {"type": "response", "body": "Stopped."})]


async def test_dismissal_of_idle_session_answers_once(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await complete(a, gw.events[0])
    n_acts = len(client.activities)
    await deliver(a, dismissal())
    await a.wait_idle()
    assert [c.get("body") for s, c, *_ in client.activities[n_acts:]] == ["Stopped."]


async def test_new_turn_clears_quiet_stop(env):
    """R21: a quiet un-delegation stop that no stop signal followed leaves the session in
    ``outbound.quiet_stop``; a new turn clears it, so a later Stop of that turn is answered."""
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await deliver(a, undelegated_event())
    await a.send(f"{D_ISSUE}:1", "⚡ Stopped.", reply_to=gw.events[-1].message_id,
                 metadata={"notify": True})
    await complete(a, gw.events[0], ProcessingOutcome.CANCELLED)
    await a.wait_idle()
    assert D_SID in a.outbound.quiet_stop  # no stop signal came
    await deliver(a, prompted(D_SID, D_ISSUE, "again", "act-2"))
    assert D_SID not in a.outbound.quiet_stop
    turn = gw.events[-1]
    assert turn.text.endswith("again")
    n = len(client.activities)
    await deliver(a, prompted(D_SID, D_ISSUE, "", "act-stop-3", signal="stop"))
    await a.send(f"{D_ISSUE}:1", "⚡ Stopped.", reply_to=gw.events[-1].message_id,
                 metadata={"notify": True})
    await complete(a, turn, ProcessingOutcome.CANCELLED)
    await a.wait_idle()
    assert [c.get("body") for s, c, *_ in client.activities[n:]] == ["Stopped."]


# ------------------------------------------------------- delegation timer


def issue_delegated_event():
    ev = copy.deepcopy(ISSUE_DELEGATED)
    ev["updatedFrom"] = {"delegateId": None}
    return ev


async def test_delegation_wait_opens_session_once(env):
    a, client, gw, store, order = env
    issue = ISSUE_DELEGATED["data"]["id"]
    await deliver(a, issue_delegated_event(), issue_delegated_event())
    timer = a.opener.delegation_timers[issue]
    await a._execute(AwaitDelegation(issue, 0.05), {})
    assert a.opener.delegation_timers[issue] is timer  # no second timer while pending
    await asyncio.sleep(0.2)
    await a.wait_idle()
    opened = [c for c in client.calls if c[0] == "create_session_on_issue"]
    assert opened == [("create_session_on_issue", issue)]
    assert len(gw.events) == 1
    ev = gw.events[0]
    assert "You have been delegated RET-61." in ev.text
    assert "Second test ticket" in ev.text  # snapshot
    assert ev.source.chat_id == f"{issue}:1" and ev.source.user_id == HUMAN
    row = store.session("sess-issue")
    assert row is not None and row.plugin_created
    assert thoughts(client)[0][:2] == ("sess-issue", "On it")


async def test_delegation_wait_reuses_existing_app_session(env):
    a, client, gw, store, order = env
    issue = ISSUE_DELEGATED["data"]["id"]
    client.app_sessions = [{"id": "sess-old"}]
    await deliver(a, issue_delegated_event())
    await asyncio.sleep(0.2)
    await a.wait_idle()
    assert not [c for c in client.calls if c[0] == "create_session_on_issue"]
    assert store.session("sess-old").plugin_created
    assert len(gw.events) == 1


async def test_delegation_wait_cancelled_by_created(env):
    a, client, gw, store, order = env
    await a._execute(AwaitDelegation(D_ISSUE, 0.05), {})
    await deliver(a, DELEGATION)
    await asyncio.sleep(0.2)
    await a.wait_idle()
    assert not [c for c in client.calls if c[0] in ("create_session_on_issue",
                                                     "app_sessions_on_issue")]
    assert len(gw.events) == 1


# ------------------------------------------------- plain comments (RET-108)


async def test_toplevel_comment_on_delegated_is_context_not_a_session(env):
    """RET-108: a plain top-level comment opens no session and runs no turn; the next
    turn in the delegation thread sees it in the digest."""
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await complete(a, gw.events[0])
    comment = copy.deepcopy(COMMENT_PLAIN)
    comment["data"]["issueId"] = D_ISSUE
    comment["data"]["issue"]["id"] = D_ISSUE
    await deliver(a, comment)
    assert len(gw.events) == 1
    assert not [c for c in client.calls if "session" in c[0] and c[0] != "update_session"]
    assert [s.agent_session_id for s in store.sessions_for_issue(D_ISSUE)] == [D_SID]
    assert not [x for x in client.activities if x[0] != D_SID]
    await deliver(a, prompted(D_SID, D_ISSUE, "next", "act-2"))
    assert len(gw.events) == 2
    text = gw.events[1].text
    assert text.startswith("Since your last turn:")
    assert 'Comment: "top-level comment with no mention" (Test User)' in text
    assert store.pending_context(D_ISSUE) == []


async def test_existing_comment_session_keeps_working(env):
    """RET-108: a comment session opened before the change still takes prompts."""
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await complete(a, gw.events[0])
    store.record_session("sess-comment", D_ISSUE, "cmt-old", "comment", plugin_created=True)
    await deliver(a, prompted("sess-comment", D_ISSUE, "follow-up", "act-c1"))
    assert len(gw.events) == 2
    ev = gw.events[1]
    assert ev.source.chat_id == f"{D_ISSUE}:1" and ev.source.thread_id is None
    assert "follow-up" in ev.text


# ------------------------------------------------------------ auto-start


async def test_auto_start_only_for_human_delegation():
    # human creator, unstarted -> move
    a, client, gw, store, listener, order = _new_adapter()
    assert await a.connect()
    await deliver(a, DELEGATION)
    assert ("move_to_first_started", D_ISSUE, TEAM) in client.calls
    await a.disconnect()

    # automation (bot) creator -> no move
    a, client, gw, store, listener, order = _new_adapter()
    assert await a.connect()
    bot = copy.deepcopy(DELEGATION)
    bot["agentSession"]["creator"] = None
    bot["botActor"] = {"id": "bot-1", "type": "workflow", "name": "Triage rule"}
    await deliver(a, bot)
    assert len(gw.events) == 1
    assert not [c for c in client.calls if c[0] == "move_to_first_started"]
    await a.disconnect()

    # started state -> no move; auto_start off -> no move
    for kw, state in (({}, "started"), ({"auto_start": False}, "unstarted")):
        a, client, gw, store, listener, order = _new_adapter(settings=make_settings(**kw))
        client.state_type = state
        assert await a.connect()
        await deliver(a, DELEGATION)
        assert len(gw.events) == 1
        assert not [c for c in client.calls if c[0] == "move_to_first_started"]
        await a.disconnect()


async def test_auto_start_not_on_later_turns(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await complete(a, gw.events[0])
    await deliver(a, prompted(D_SID, D_ISSUE, "more", "act-2"))
    moves = [c for c in client.calls if c[0] == "move_to_first_started"]
    assert len(moves) == 1


# ---------------------------------------------------------- refusal / acks


async def test_refusal_posts_error_no_turn():
    a, client, gw, store, listener, order = _new_adapter(
        settings=make_settings(allow_all_users=False))
    assert await a.connect()
    await deliver(a, DELEGATION)
    assert gw.events == []
    errors = [(sid, c["body"], eph) for sid, c, eph, *_ in client.activities
              if c["type"] == "error"]
    assert errors == [(D_SID, REFUSAL_TEXT, False)]
    await a.disconnect()


async def test_ack_failure_does_not_block_turn_or_degrade(env):
    a, client, gw, store, order = env
    client.fail_activity = True
    await deliver(a, DELEGATION)
    assert len(gw.events) == 1
    assert a.degraded is False
    assert a.ack_degraded is True


# ------------------------------------------------------------ controls


async def test_approval_answer_resolves_card(env, monkeypatch):
    a, client, gw, store, order = env
    resolved = []
    monkeypatch.setattr(sessions_open_mod, "_approval_refusal", lambda *a, **k: None)
    monkeypatch.setattr(sessions_open_mod, "_resolve_approval_card",
                        lambda sk, choice, rid, *, actor_id: resolved.append(
                            (sk, choice, rid, actor_id)) or 1)
    await deliver(a, DELEGATION)
    store.put_control("req-1", "approval", D_SID, 1, ["once", "session", "deny"],
                      session_key="agent:main:linear:dm:x:1")
    await deliver(a, prompted(D_SID, D_ISSUE, "  allow ONCE ", "act-a"))
    assert resolved == [("agent:main:linear:dm:x:1", "once", "req-1", HUMAN)]
    assert store.control_for_session(D_SID) is None
    assert len(gw.events) == 1  # no new turn


async def test_approval_unrecognised_answer_reasks(env, monkeypatch):
    a, client, gw, store, order = env
    monkeypatch.setattr(sessions_open_mod, "_resolve_approval_card",
                        lambda *a, **k: pytest.fail("must not resolve"))
    store.put_control("req-1", "approval", D_SID, 1, ["once", "session", "deny"],
                      session_key="sk")
    await deliver(a, prompted(D_SID, D_ISSUE, "yes please", "act-a"))
    sid, content, eph, signal, meta = client.activities[-1]
    assert (sid, content["type"], signal) == (D_SID, "elicitation", "select")
    assert [o["value"] for o in meta["options"]] == ["once", "session", "deny"]
    assert store.control_for_session(D_SID) is not None
    assert gw.events == []


async def test_approval_refused_actor_keeps_control(env, monkeypatch):
    a, client, gw, store, order = env
    monkeypatch.setattr(sessions_open_mod, "_approval_refusal", lambda *a, **k: "Alice")
    monkeypatch.setattr(sessions_open_mod, "_refusal_text", lambda who: f"only {who}")
    monkeypatch.setattr(sessions_open_mod, "_resolve_approval_card",
                        lambda *a, **k: pytest.fail("must not resolve"))
    store.put_control("req-1", "approval", D_SID, 1, ["once", "deny"], session_key="sk")
    await deliver(a, prompted(D_SID, D_ISSUE, "deny", "act-a"))
    assert client.activities[-1][1] == {"type": "thought", "body": "only Alice"}
    assert store.control_for_session(D_SID) is not None


async def test_clarify_answer_resolves(env, monkeypatch):
    a, client, gw, store, order = env
    got = []
    monkeypatch.setattr(sessions_open_mod, "_resolve_clarify",
                        lambda rid, answer: got.append((rid, answer)) or True)
    store.put_control("clar-1", "clarify", D_SID, 1, [], session_key="sk")
    await deliver(a, prompted(D_SID, D_ISSUE, "the blue one", "act-c"))
    assert got == [("clar-1", "the blue one")]
    assert store.control_for_session(D_SID) is None
    assert gw.events == []


# ------------------------------------------------------------- lifecycle


async def test_fatal_decision_sets_fatal_and_unregisters():
    a, client, gw, store, listener, order = _new_adapter()
    assert await a.connect()
    await deliver(a, {"type": "OAuthApp", "action": "revoked"})
    assert a.has_fatal_error
    assert a.fatal_error_retryable is False
    assert "default" in listener.unregistered
    await a.disconnect()


async def test_connect_registers_endpoint_and_adapters_map():
    a, client, gw, store, listener, order = _new_adapter()
    a.set_owner_profile("work")
    assert await a.connect()
    assert ADAPTERS["work"] is a
    ep = listener.endpoints["work"]
    assert ep.client_id == "cid" and ep.webhook_secret() == b"ws"
    assert ep.seen("w1") is False and ep.seen("w1") is True
    assert a._router_ctx.app_user_id == APP
    assert a._router_ctx.app_user_handle == "hermestest"
    await a.disconnect()
    assert "work" not in ADAPTERS
    assert "work" in listener.unregistered
    assert client.closed


async def test_connect_fails_on_listener_start_error():
    listener = FakeListener(start_error=OSError("address in use"))
    a, client, gw, store, _, order = _new_adapter(listener=listener)
    assert await a.connect() is False
    assert a.has_fatal_error
    assert "default" not in ADAPTERS
    assert "default" in listener.unregistered


async def test_connect_fails_on_settings_error(caplog):
    a = LinearAdapter(PlatformConfig(enabled=True), get_config=lambda k, d=None: d,
                      client=FakeClient([]), store=Store.open(":memory:"),
                      listener=FakeListener())
    a._write_runtime_status_safe = lambda *args, **kw: None
    with caplog.at_level(logging.ERROR):
        assert await a.connect() is False
    assert a.has_fatal_error and a.fatal_error_retryable is False
    assert "client_id" in caplog.text


async def test_connect_warns_when_only_gateway_allowlist_set(monkeypatch, caplog):
    monkeypatch.setenv("GATEWAY_ALLOWED_USERS", "someone")
    monkeypatch.delenv("LINEAR_ALLOWED_USERS", raising=False)
    a, client, gw, store, listener, order = _new_adapter()
    with caplog.at_level(logging.WARNING):
        assert await a.connect()
    assert "GATEWAY_ALLOWED_USERS" in caplog.text
    await a.disconnect()


async def test_connect_real_listener_port0():
    listener_mod._reset_listener_for_tests()
    order: list = []
    client = FakeClient(order)
    a = LinearAdapter(PlatformConfig(enabled=True), settings=make_settings(),
                      client=client, store=Store.open(":memory:"))
    a._write_runtime_status_safe = lambda *args, **kw: None
    gw = Gateway(order)
    gw.adapter = a
    a.handle_message = gw
    try:
        assert await a.connect()
        lst = listener_mod.get_listener("127.0.0.1", 0)
        assert lst.running and lst.bound_port
        payload = {**DELEGATION, "webhookTimestamp": int(time.time() * 1000),
                   "webhookId": "wh-1", "oauthClientId": "cid"}
        body = json.dumps(payload).encode()
        sig = hmac.new(b"ws", body, hashlib.sha256).hexdigest()
        async with aiohttp.ClientSession() as http:
            async with http.post(f"http://127.0.0.1:{lst.bound_port}/linear/default/webhook",
                                 data=body, headers={"Linear-Signature": sig}) as resp:
                assert resp.status == 200
        for _ in range(50):
            if gw.events:
                break
            await asyncio.sleep(0.02)
        await a.wait_idle()
        assert len(gw.events) == 1
    finally:
        await a.disconnect()
        await listener_mod.get_listener("127.0.0.1", 0).wait_idle()
        assert not listener_mod.get_listener("127.0.0.1", 0).running
        listener_mod._reset_listener_for_tests()


# ---------------------------------------------------------------- access


async def test_access_policy_attributes_and_resolved_ids():
    uid = "00000000-0000-4000-8000-0000000000aa"
    a, client, gw, store, listener, order = _new_adapter(settings=make_settings(
        allow_all_users=False, allowed_users=frozenset({uid, "alice@example.com"})))
    client.user_emails[HUMAN] = "Alice@Example.com"
    assert await a.connect()
    assert a._dm_policy == a._group_policy == "allowlist"
    assert a._group_allow_from == set()
    assert a.resolved_allowlist_user_ids() == {uid}
    assert a._is_dm_allowed(uid) and not a._is_dm_allowed(HUMAN)
    await deliver(a, DELEGATION)  # creator HUMAN admitted via email
    assert len(gw.events) == 1
    assert HUMAN in a.resolved_allowlist_user_ids()
    assert a._is_dm_allowed(HUMAN)
    await a.disconnect()


async def test_allow_all_adds_star():
    a, client, gw, store, listener, order = _new_adapter()
    assert await a.connect()
    assert "*" in a.resolved_allowlist_user_ids()
    assert a._is_dm_allowed("anyone")
    await a.disconnect()


async def test_get_chat_info(env):
    a, client, gw, store, order = env
    store.upsert_ticket(D_ISSUE, identifier="RET-62")
    info = await a.get_chat_info(f"{D_ISSUE}:1")
    assert info["type"] == "dm" and "RET-62" in info["name"]


async def test_get_chat_info_chat_key(env):
    a, client, gw, store, order = env
    chat_id = "chat:abcdef1234-5678-4000-8000-000000000000"
    info = await a.get_chat_info(chat_id)
    assert info == {"name": "Linear chat abcdef12", "type": "dm", "chat_id": chat_id}
    # an issue key still names the issue (fallback to the raw id without a ticket row)
    info = await a.get_chat_info("issue-9:2")
    assert info == {"name": "Linear issue-9", "type": "dm", "chat_id": "issue-9:2"}


async def test_dispatch_error_frees_fifo(env, monkeypatch):
    a, client, gw, store, order = env
    real = a.build_source
    calls = {"n": 0}

    def flaky(*args, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("profile route rejected")
        return real(*args, **kw)

    monkeypatch.setattr(a, "build_source", flaky)
    await deliver(a, DELEGATION)
    assert gw.events == [] and a.turns.inflight == {}
    await deliver(a, prompted(D_SID, D_ISSUE, "again", "act-2"))
    assert len(gw.events) == 1



# ------------------------------------------------- robustness (fix round 1)


async def _until(pred, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        await asyncio.sleep(0.01)
    return pred()


async def deliver_nowait(a, *events):
    """Queue events and wait for the worker only (not for turn tasks)."""
    for ev in events:
        a.deliver(copy.deepcopy(ev))
    await a._events.join()


async def test_fifo_release_after_real_base_session_guard():
    a, client, gw, store, listener, order = _new_adapter()
    del a.handle_message  # the REAL BasePlatformAdapter.handle_message path
    handled, busy, completed = [], [], []

    async def handler(event):
        handled.append(event.message_id)
        await asyncio.sleep(0.02)
        return None

    a.set_message_handler(handler)
    real_busy = a._handle_message_while_active

    async def busy_spy(event, session_key):
        busy.append(event.message_id)
        return await real_busy(event, session_key)

    a._handle_message_while_active = busy_spy
    real_complete = a.on_processing_complete

    async def complete_spy(event, outcome):
        completed.append((event.message_id, outcome))
        return await real_complete(event, outcome)

    a.on_processing_complete = complete_spy
    assert await a.connect()
    try:
        await deliver_nowait(a, DELEGATION, prompted(D_SID, D_ISSUE, "more", "act-2"))
        first, second = f"{D_SID}:{D_ACT}", f"{D_SID}:act-2"
        assert await _until(lambda: len(completed) == 2, 5.0), (handled, busy, completed)
        assert handled == [first, second]
        assert busy == []  # the second turn never took the base's busy path
        assert completed == [(first, ProcessingOutcome.SUCCESS),
                             (second, ProcessingOutcome.SUCCESS)]
        await a.wait_idle()
        assert a.turns.inflight == {} and a.turns.queues == {}
    finally:
        await a.disconnect()


async def test_stop_before_handoff_cancels_dispatch(env):
    a, client, gw, store, order = env
    client.snapshot_delay = 5.0  # first-turn dispatch parks in the snapshot fetch
    await deliver_nowait(a, DELEGATION)
    await asyncio.sleep(0.05)
    assert gw.events == [] and a.turns.inflight  # in flight, not handed off yet
    await deliver(a, prompted(D_SID, D_ISSUE, "", "act-stop", signal="stop"))
    assert gw.events == []  # neither the turn nor a /stop reached the gateway
    assert a.turns.inflight == {}
    responses = [(sid, c["body"]) for sid, c, *_ in client.activities if c["type"] == "response"]
    assert responses == [(D_SID, "Stopped.")]
    client.snapshot_delay = 0.0
    await deliver(a, prompted(D_SID, D_ISSUE, "again", "act-2"))
    assert [e.message_id for e in gw.events] == [f"{D_SID}:act-2"]  # FIFO is free


async def test_unadmitted_turn_frees_fifo(env, caplog):
    a, client, gw, store, order = env
    gw.admit = False  # handle_message returns but the base never starts processing
    with caplog.at_level(logging.WARNING):
        await deliver(a, DELEGATION)
    assert len(gw.events) == 1
    assert a.turns.inflight == {}
    assert "not admitted" in caplog.text
    gw.admit = True
    await deliver(a, prompted(D_SID, D_ISSUE, "again", "act-2"))
    assert len(gw.events) == 2


async def test_turn_safety_timeout_frees_fifo(env, monkeypatch, caplog):
    from hermes_linear import constants
    a, client, gw, store, order = env
    monkeypatch.setattr(constants, "TURN_SAFETY_TIMEOUT_S", 0.05)
    with caplog.at_level(logging.ERROR):
        await deliver(a, DELEGATION)
        await deliver(a, prompted(D_SID, D_ISSUE, "more", "act-2"))
        assert len(gw.events) == 1
        assert await _until(lambda: len(gw.events) == 2, 2.0)
    assert gw.events[1].message_id == f"{D_SID}:act-2"
    assert "safety timeout" in caplog.text


async def test_slow_linear_does_not_block_next_event_ack(env):
    a, client, gw, store, order = env
    client.activity_delay[D_SID] = 5.0  # the first event's ack hangs
    a.deliver(copy.deepcopy(DELEGATION))
    a.deliver(copy.deepcopy(MENTION))
    assert await _until(lambda: any(sid == M_SID for sid, *_ in client.activities), 1.0)
    assert await _until(lambda: any(e.source.thread_id == M_SID for e in gw.events), 1.0)


async def test_dispatch_exception_before_handoff_frees_fifo(env, monkeypatch):
    a, client, gw, store, order = env
    real = store.pending_context_batch
    calls = {"n": 0}

    def flaky(issue_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db locked")
        return real(issue_id)

    monkeypatch.setattr(store, "pending_context_batch", flaky)
    await deliver(a, DELEGATION)
    assert gw.events == [] and a.turns.inflight == {}
    errors = [sid for sid, c, *_ in client.activities if c["type"] == "error"]
    assert errors == [D_SID]
    await deliver(a, prompted(D_SID, D_ISSUE, "again", "act-2"))
    assert len(gw.events) == 1


async def test_connect_twice_does_not_reregister(env, caplog):
    a, client, gw, store, order = env
    worker = a._worker
    with caplog.at_level(logging.INFO):
        assert await a.connect() is True
    assert a._worker is worker
    assert "already connected" in caplog.text


async def test_deliver_after_disconnect_is_noop(caplog):
    a, client, gw, store, listener, order = _new_adapter()
    assert await a.connect()
    await a.disconnect()
    assert a._events is None
    with caplog.at_level(logging.WARNING):
        a.deliver(copy.deepcopy(DELEGATION))
    assert "not connected" in caplog.text


# ------------------------------------------------- task sub-tickets (RET-107)

PARENT = "00000000-0000-4000-8000-0000000000aa"
TASK_TEXT = "This is a task of RET-94; work on it continues in RET-94's session."


def task_issue(issue_id, *, title="T1 · Alpha", creator=APP, parent=PARENT):
    return {"id": issue_id, "identifier": "RET-200", "title": title,
            "creator": {"id": creator} if creator else None,
            "parent": {"id": parent, "identifier": "RET-94"} if parent else None}


def responses(client):
    return [(sid, c["body"]) for sid, c, *_ in client.activities if c["type"] == "response"]


@pytest.fixture
def task_env(env):
    a, client, gw, store, order = env
    store.upsert_ticket(PARENT, identifier="RET-94")
    store.set_mode(PARENT, "delegated", 1)
    return env


async def test_task_parent_rules(task_env):
    a, client, gw, store, order = task_env
    client.issues["i1"] = task_issue("i1")
    assert await a._task_parent("i1", "T1 · Alpha") == "RET-94"
    assert await a._task_parent("i1", None) == "RET-94"  # no title in the payload: fetched
    n = len(client.calls)
    assert await a._task_parent("i1", "Plain title") is None
    assert client.calls[n:] == []  # payload title decides without a fetch
    client.issues["i2"] = task_issue("i2", creator=HUMAN)  # a human's `T1 ·` child
    assert await a._task_parent("i2", "T1 · Alpha") is None
    client.issues["i3"] = task_issue("i3", parent="not-delegated")
    assert await a._task_parent("i3", "T1 · Alpha") is None
    client.issues["i4"] = task_issue("i4", parent=None)
    assert await a._task_parent("i4", "T1 · Alpha") is None
    client.issues["i5"] = task_issue("i5", title="Renamed")
    assert await a._task_parent("i5", None) is None
    assert await a._task_parent("missing", "T1 · Alpha") is None  # lookup fails: allowed


async def test_delegated_task_ticket_created_replies_once(task_env):
    a, client, gw, store, order = task_env
    client.issues[D_ISSUE] = task_issue(D_ISSUE)
    ev = copy.deepcopy(DELEGATION)
    ev["agentSession"]["issue"]["title"] = "T1 · Alpha"
    await deliver(a, ev)
    assert responses(client) == [(D_SID, TASK_TEXT)]
    assert gw.events == [] and store.ticket(D_ISSUE).mode != "delegated"
    # The Issue update for the same delegation arrives after: no second reply.
    up = issue_delegated_event()
    up["data"].update(id=D_ISSUE, title="T1 · Alpha")
    await deliver(a, up)
    await asyncio.sleep(0.2)
    await a.wait_idle()
    assert responses(client) == [(D_SID, TASK_TEXT)] and gw.events == []
    assert not [c for c in client.calls if c[0] in ("create_session_on_issue",
                                                     "app_sessions_on_issue")]


async def test_delegated_task_ticket_timer_path_replies(task_env):
    a, client, gw, store, order = task_env
    issue = ISSUE_DELEGATED["data"]["id"]
    client.issues[issue] = task_issue(issue)
    up = issue_delegated_event()
    up["data"]["title"] = "T1 · Alpha"
    await deliver(a, up)
    assert store.ticket(issue).mode != "delegated"
    await asyncio.sleep(0.2)
    await a.wait_idle()
    assert responses(client) == [("sess-issue", TASK_TEXT)]
    assert gw.events == [] and store.ticket(issue).mode != "delegated"
    assert store.session("sess-issue").plugin_created
    assert not thoughts(client)  # no "On it" ack: no turn


async def test_human_task_titled_child_still_delegates(task_env):
    a, client, gw, store, order = task_env
    client.issues[D_ISSUE] = task_issue(D_ISSUE, creator=HUMAN)
    ev = copy.deepcopy(DELEGATION)
    ev["agentSession"]["issue"]["title"] = "T1 · Alpha"
    await deliver(a, ev)
    assert responses(client) == [] and len(gw.events) == 1
    assert store.ticket(D_ISSUE).mode == "delegated"


# ------------------------------------------- session title (RET-308 §2)


def title_writes(client):
    return [c[1:] for c in client.calls if c[0] == "update_session"]


D_TITLE = f"RET-62 · {DELEGATION['agentSession']['issue']['title']}"


async def test_set_title_written_after_ack(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    assert title_writes(client) == [(D_SID, D_TITLE)]
    ack = order.index(("activity", "thought", "On it"))
    assert order.index(("update_session", D_SID, D_TITLE)) > ack
    assert len(gw.events) == 1


async def test_set_title_waits_for_delayed_ack(env):
    a, client, gw, store, order = env
    client.activity_delay[D_SID] = 0.2  # the turn's "On it" ack is slow
    await deliver(a, DELEGATION)
    ack = order.index(("activity", "thought", "On it"))
    assert order.index(("update_session", D_SID, D_TITLE)) > ack
    assert title_writes(client) == [(D_SID, D_TITLE)] and len(gw.events) == 1


async def test_set_title_write_bounded(env, monkeypatch, caplog):
    a, client, gw, store, order = env
    monkeypatch.setattr(sessions_open_mod, "ACK_TIMEOUT_S", 0.05)
    client.update_delay = 5.0  # the title write hangs
    start = time.monotonic()
    with caplog.at_level(logging.WARNING):
        await deliver(a, DELEGATION)
    assert time.monotonic() - start < 2.0  # cancelled at the bound, not after 5 s
    assert title_writes(client) == [(D_SID, D_TITLE)] and client.updates_done == []
    assert len(gw.events) == 1  # the turn never waited for the title
    warns = [r.getMessage() for r in caplog.records
             if r.levelno == logging.WARNING and "title" in r.getMessage()]
    assert len(warns) == 1 and D_SID in warns[0] and "TimeoutError" in warns[0]


async def test_set_title_failure_logged_turn_runs(env, caplog):
    a, client, gw, store, order = env
    client.fail_update = True
    with caplog.at_level(logging.WARNING):
        await deliver(a, DELEGATION)
    assert len(gw.events) == 1  # the turn still started
    warns = [r.getMessage() for r in caplog.records
             if r.levelno == logging.WARNING and "title" in r.getMessage()]
    assert len(warns) == 1
    assert D_SID in warns[0] and "RuntimeError" in warns[0]
    assert "secret detail" not in caplog.text and D_TITLE not in caplog.text


async def test_mention_writes_no_title(env):
    a, client, gw, store, order = env
    await deliver(a, MENTION)
    assert len(gw.events) == 1 and title_writes(client) == []


async def test_delegation_wait_new_session_titled_once(env):
    a, client, gw, store, order = env
    await deliver(a, issue_delegated_event(), issue_delegated_event())
    await asyncio.sleep(0.2)
    await a.wait_idle()
    title = "RET-61 · Test ticket for neo"
    assert title_writes(client) == [("sess-issue", title)]
    ack = order.index(("activity", "thought", "On it"))
    assert order.index(("update_session", "sess-issue", title)) > ack
    assert len(gw.events) == 1


async def test_delegation_wait_title_waits_for_delayed_ack(env):
    a, client, gw, store, order = env
    client.activity_delay["sess-issue"] = 0.2  # the opened session's ack is slow
    await deliver(a, issue_delegated_event())
    await asyncio.sleep(0.1)
    await a.wait_idle()
    title = "RET-61 · Test ticket for neo"
    ack = order.index(("activity", "thought", "On it"))
    assert order.index(("update_session", "sess-issue", title)) > ack
    assert title_writes(client) == [("sess-issue", title)] and len(gw.events) == 1


async def test_delegation_wait_reused_session_not_titled(env):
    a, client, gw, store, order = env
    client.app_sessions = [{"id": "sess-old"}]
    await deliver(a, issue_delegated_event())
    await asyncio.sleep(0.2)
    await a.wait_idle()
    assert len(gw.events) == 1 and title_writes(client) == []


async def test_delegation_wait_title_failure_turn_runs(env, caplog):
    a, client, gw, store, order = env
    client.fail_update = True
    with caplog.at_level(logging.WARNING):
        await deliver(a, issue_delegated_event())
        await asyncio.sleep(0.2)
        await a.wait_idle()
    assert len(gw.events) == 1
    assert "sess-issue" in caplog.text and "RuntimeError" in caplog.text


async def test_declined_task_ticket_timer_path_not_titled(task_env):
    a, client, gw, store, order = task_env
    issue = ISSUE_DELEGATED["data"]["id"]
    client.issues[issue] = task_issue(issue)
    up = issue_delegated_event()
    up["data"]["title"] = "T1 · Alpha"
    await deliver(a, up)
    await asyncio.sleep(0.2)
    await a.wait_idle()
    assert responses(client) == [("sess-issue", TASK_TEXT)] and title_writes(client) == []


# ------------------------------------- PR attachment webhook (RET-308 §3.2)


PR_URL = "https://github.com/x/y/pull/12"
PR_LINK = [{"label": "Pull request", "url": PR_URL}]


def pr_attachment(issue=D_ISSUE, url=PR_URL):
    return {
        "type": "Attachment", "action": "create", "createdAt": "2026-11-21T21:00:00Z",
        "webhookId": "wh-att", "actor": {"id": HUMAN, "name": "Test User", "type": "user"},
        "data": {"id": "A1", "issueId": issue, "title": "PR #12", "url": url,
                 "updatedAt": "t"},
    }


@pytest.fixture
def plan_requests(env, monkeypatch):
    a = env[0]
    seen: list[tuple] = []
    monkeypatch.setattr(a.plans, "request", lambda sid, issue: seen.append((sid, issue)))
    return seen


async def test_pr_attachment_links_newest_delegation_session(env, plan_requests):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    store.record_session("sess-d-new", D_ISSUE, None, "delegation")  # re-delegated since
    await deliver(a, pr_attachment())
    assert client.links == [("sess-d-new", PR_LINK)]
    assert plan_requests == []  # not a superpowers session
    assert store.is_superpowers("sess-d-new") is False  # the webhook never marks
    assert any(i.kind == "attachment" for i in store.pending_context(D_ISSUE))  # AddContext too


async def test_pr_attachment_rebuilds_superpowers_session(env, plan_requests):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    store.mark_superpowers(D_SID, D_ISSUE)
    await deliver(a, pr_attachment())
    assert client.links == [(D_SID, PR_LINK)]
    assert plan_requests == [(D_SID, D_ISSUE)]


async def test_link_pr_without_delegation_session_is_noop(env, plan_requests):
    from hermes_linear.models import LinkPR

    a, client, gw, store, order = env
    await a._execute(LinkPR("I-none", PR_URL), {})  # never raises
    await a.wait_idle()
    assert client.links == [] and plan_requests == []


async def test_pr_attachment_link_failure_logged(env, plan_requests, caplog):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    store.mark_superpowers(D_SID, D_ISSUE)
    client.fail_update = True
    with caplog.at_level(logging.WARNING):
        await deliver(a, pr_attachment())
    warns = [r.getMessage() for r in caplog.records
             if r.levelno == logging.WARNING and "PR link" in r.getMessage()]
    assert len(warns) == 1 and D_SID in warns[0] and "RuntimeError" in warns[0]
    assert "secret detail" not in caplog.text
    assert plan_requests == [(D_SID, D_ISSUE)]  # the rebuild doesn't depend on the link


async def test_link_pr_failure_after_sid_names_session(env, monkeypatch, caplog):
    """A failure once the session is known names the sid plus the error type."""
    from hermes_linear.models import LinkPR

    a, client, gw, store, order = env
    await deliver(a, DELEGATION)

    def boom(sid, issue):
        raise ValueError("secret detail")

    monkeypatch.setattr(a.plans, "request", boom)
    store.mark_superpowers(D_SID, D_ISSUE)
    with caplog.at_level(logging.WARNING):
        await a._execute(LinkPR(D_ISSUE, PR_URL), {})  # never raises
        await a.wait_idle()
    warns = [r.getMessage() for r in caplog.records
             if r.levelno == logging.WARNING and "PR link" in r.getMessage()]
    assert warns == [f"linear: PR link for session {D_SID} failed: ValueError"]
    assert "secret detail" not in caplog.text


async def test_link_pr_failure_before_sid_names_issue(env, plan_requests, monkeypatch,
                                                      caplog):
    """A failure before any sid is known names the issue id and says so."""
    from hermes_linear.models import LinkPR

    a, client, gw, store, order = env

    def boom(issue):
        raise KeyError("secret detail")

    monkeypatch.setattr(store, "newest_delegation_session", boom)
    with caplog.at_level(logging.WARNING):
        await a._execute(LinkPR("I-x", PR_URL), {})  # never raises
    warns = [r.getMessage() for r in caplog.records
             if r.levelno == logging.WARNING and "PR link" in r.getMessage()]
    assert warns == ["linear: PR link for issue I-x failed before its session was known "
                     "(session lookup): KeyError"]
    assert "secret detail" not in caplog.text
    assert client.links == [] and plan_requests == []


async def test_pr_attachment_link_bounded(env, plan_requests, monkeypatch, caplog):
    from hermes_linear import presentation

    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    monkeypatch.setattr(presentation, "PR_LINK_TIMEOUT_S", 0.05)
    client.update_delay = 5.0
    start = time.monotonic()
    with caplog.at_level(logging.WARNING):
        await deliver(a, pr_attachment())
    assert time.monotonic() - start < 2.0
    assert "PR link" in caplog.text and "TimeoutError" in caplog.text


# Live test (RET-321): Linear clears a session's plan when a human prompts it again, so a
# superpowers session's checklist is rebuilt at the start of every turn.

async def test_new_turn_rebuilds_superpowers_plan(env, plan_requests):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    store.mark_superpowers(D_SID, D_ISSUE)
    plan_requests.clear()
    await deliver(a, prompted(D_SID, D_ISSUE, "ok", "act-again"))
    assert plan_requests == [(D_SID, D_ISSUE)]


async def test_new_turn_skips_plan_for_unmarked_session(env, plan_requests):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await deliver(a, prompted(D_SID, D_ISSUE, "ok", "act-again"))
    assert plan_requests == []


async def test_new_turn_plan_request_failure_never_fails_turn(env, monkeypatch, caplog):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    store.mark_superpowers(D_SID, D_ISSUE)

    def boom(sid, issue):
        raise ValueError("secret detail")

    monkeypatch.setattr(a.plans, "request", boom)
    with caplog.at_level(logging.WARNING):
        await deliver(a, prompted(D_SID, D_ISSUE, "ok", "act-again"))
    warns = [r.getMessage() for r in caplog.records
             if r.levelno == logging.WARNING and "plan rebuild" in r.getMessage()]
    assert warns == [f"linear: plan rebuild for session {D_SID} failed: ValueError"]
    assert "secret detail" not in caplog.text
    assert a.turns.has_work(D_SID)  # the turn still started


# ------------------------------- RET-309 §3.1: chats (no issue) skip ticket-only paths


C_SID = "abcdef12-0000-4000-8000-0000000000c1"
C_CHAT = f"chat:{C_SID}"
C_PROMPT = "hello from the Workbench chat"
C_HEADER = f"[Linear chat · session {C_SID} · Mike]"


def chat_event(src: dict | None = None, *, sid: str = C_SID, body: str | None = None,
               activity_id: str | None = None) -> dict:
    """``src`` (default: the mention ``created``) as an issueless chat event, author Mike."""
    ev = copy.deepcopy(MENTION if src is None else src)
    s = ev["agentSession"]
    s.pop("issueId", None)
    s.pop("issue", None)
    s["id"] = sid
    s["sourceMetadata"] = None
    s["creator"]["name"] = "Mike"
    if isinstance(s.get("comment"), dict):
        s["comment"].pop("issueId", None)
    ev["agentActivity"]["agentSessionId"] = sid
    ev["agentActivity"]["user"]["name"] = "Mike"
    if src is None:
        ev["promptContext"] = C_PROMPT
    if body is not None:
        ev["agentActivity"]["content"]["body"] = body
    if activity_id is not None:
        ev["agentActivity"]["id"] = activity_id
    return ev


def chat_turn(text: str = f"{C_HEADER}\n\n{C_PROMPT}", *, first_turn: bool = True,
              activity_id: str = "act-c1"):
    from hermes_linear.models import StartTurn

    return StartTurn(agent_session_id=C_SID, activity_id=activity_id, issue_id=None,
                     chat_id=C_CHAT, thread_id=None, user_id=HUMAN, user_name="Mike",
                     text=text, first_turn=first_turn, ack="On it.")


async def test_hand_off_chat_skips_ticket_context(env, monkeypatch):
    a, client, gw, store, order = env
    store.record_session(C_SID, None, None, "chat")
    reads: list = []
    for name in ("pending_context_batch", "consume_context"):
        real = getattr(store, name)
        monkeypatch.setattr(store, name,
                            lambda *args, _n=name, _r=real, **kw: (reads.append((_n, args)),
                                                                  _r(*args, **kw))[1])
    timers: list = []
    real_cancel = a.opener.cancel_delegation_timer
    monkeypatch.setattr(a.opener, "cancel_delegation_timer",
                        lambda issue_id: (timers.append(issue_id), real_cancel(issue_id)))
    d = chat_turn()
    await a._enqueue_turn(d, human=True)
    await a.wait_idle()
    (ev,) = gw.events
    assert ev.text == d.text
    assert (ev.source.chat_id, ev.source.thread_id) == (C_CHAT, None)
    assert reads == [] and timers == []
    assert [c for c in client.calls
            if c[0] in ("issue_snapshot", "move_to_first_started", "issue_get")] == []


async def test_chat_event_end_to_end_skips_ticket_context(env):
    a, client, gw, store, order = env
    await deliver(a, chat_event())
    (ev,) = gw.events
    assert ev.text == f"{C_HEADER}\n\n{C_PROMPT}"
    assert ev.source.chat_id == C_CHAT
    assert [c for c in client.calls
            if c[0] in ("issue_snapshot", "move_to_first_started", "issue_get")] == []


async def test_restore_plan_and_controls_skip_chat(env, plan_requests, monkeypatch):
    from hermes_linear.models import Interrupt, LinkPR

    a, client, gw, store, order = env
    store.record_session(C_SID, None, None, "chat")
    by_issue: list = []
    real = store.controls_for_issue
    monkeypatch.setattr(store, "controls_for_issue",
                        lambda issue_id: (by_issue.append(issue_id), real(issue_id))[1])
    newest: list = []
    real_newest = store.newest_delegation_session
    monkeypatch.setattr(store, "newest_delegation_session",
                        lambda issue_id: (newest.append(issue_id), real_newest(issue_id))[1])
    monkeypatch.setattr(store, "is_superpowers", lambda sid: True)  # even if it were marked
    a._restore_plan(C_SID, None)
    await a._execute(LinkPR(**{"issue_id": None, "url": PR_URL}), {})
    # The chat's own controls are still found (a stop drops its pending question).
    store.put_control("clar-c", "clarify", C_SID, 0, ["a", "b"], question="Which?")
    store.mark_control_pending("clar-c", None)
    assert [r.request_id for r in a._session_controls(C_SID)] == ["clar-c"]
    await a._execute(Interrupt(C_SID), {})
    await a.wait_idle()
    assert store.control("clar-c") is None
    assert by_issue == [] and newest == [] and plan_requests == []
    assert client.links == [] and client.calls == []


# ------------------------------- RET-309 §5: the chat-context block


C_CONTEXT = [{"issueId": "i1"}, {"type": "project", "id": "p1"}, {"type": "doc", "x": 1}]
C_BLOCK = "\n".join([
    "Chat context (attached in Linear):",
    "- Issue RET-12 · Fix login · In Progress · https://x/RET-12",
    "- Project hermes-linear · Started · https://x/p",
    '- Other: {"type":"doc","x":1}',
])


def _chat_context_env(client, store, order, monkeypatch):
    store.record_session(C_SID, None, None, "chat")
    client.session_contexts[C_SID] = {"context": C_CONTEXT, "sourceMetadata": {"type": "chat"}}
    client.issue_briefs["i1"] = {"id": "i1", "identifier": "RET-12", "title": "Fix login",
                                 "state": "In Progress", "url": "https://x/RET-12"}
    client.project_briefs["p1"] = {"id": "p1", "name": "hermes-linear", "status": "Started",
                                   "url": "https://x/p"}
    real = store.mark_chat_context
    monkeypatch.setattr(store, "mark_chat_context",
                        lambda sid, keys: (order.append(("mark", sid, sorted(keys))),
                                           real(sid, keys))[1])


async def test_chat_turn_prepends_block_and_marks_after_admission(env, monkeypatch):
    a, client, gw, store, order = env
    _chat_context_env(client, store, order, monkeypatch)
    d = chat_turn()
    await a._enqueue_turn(d, human=True)
    await a.wait_idle()
    (ev,) = gw.events
    assert ev.text == f"{C_BLOCK}\n\n{d.text}"
    raw = "raw:" + hashlib.sha1(b'{"type":"doc","x":1}').hexdigest()[:12]
    marks = [o for o in order if o[0] == "mark"]
    assert marks == [("mark", C_SID, sorted(["issue:i1", "project:p1", raw]))]
    handle = next(i for i, o in enumerate(order) if o[0] == "handle")
    assert order.index(marks[0]) > handle  # marked only after the gateway admitted it
    assert store.chat_context_shown(C_SID) == set(marks[0][2])
    assert ("issues_brief", ["i1"]) in client.calls
    assert ("projects_brief", ["p1"]) in client.calls
    # The next turn shows nothing new: no block, no brief reads.
    await complete(a, ev)
    client.calls.clear()
    d2 = chat_turn(f"{C_HEADER}\n\nagain", first_turn=False, activity_id="act-c2")
    await a._enqueue_turn(d2, human=True)
    await a.wait_idle()
    assert gw.events[-1].text == d2.text
    assert [c[0] for c in client.calls] == ["session_context"]


async def test_chat_turn_not_admitted_marks_nothing(env, monkeypatch):
    a, client, gw, store, order = env
    _chat_context_env(client, store, order, monkeypatch)
    gw.admit = False
    await a._enqueue_turn(chat_turn(), human=True)
    await a.wait_idle()
    (ev,) = gw.events
    assert ev.text.startswith(C_BLOCK)
    assert [o for o in order if o[0] == "mark"] == []
    assert store.chat_context_shown(C_SID) == set()


@pytest.mark.parametrize("mode", ["error", "timeout"])
async def test_chat_turn_context_query_fails(env, monkeypatch, caplog, mode):
    from hermes_linear import constants
    from hermes_linear.linear_client import LinearError

    a, client, gw, store, order = env
    _chat_context_env(client, store, order, monkeypatch)
    if mode == "error":
        client.context_error = LinearError("secret detail")
    else:
        monkeypatch.setattr(constants, "CHAT_CONTEXT_TIMEOUT_S", 0.05)
        client.context_delay = 5.0
    d = chat_turn()
    with caplog.at_level(logging.WARNING, logger="hermes_linear"):
        await a._enqueue_turn(d, human=True)
        await a.wait_idle()
    (ev,) = gw.events
    assert ev.text == d.text
    warns = [r.getMessage() for r in caplog.records
             if r.levelno == logging.WARNING and "chat context" in r.getMessage()]
    name = "LinearError" if mode == "error" else "TimeoutError"
    assert warns == [f"linear: chat context read failed for session {C_SID}: {name}"]
    assert "secret detail" not in caplog.text
    assert a.turns.has_work(C_SID)  # the turn still started
    assert [o for o in order if o[0] == "mark"] == []


async def test_first_context_read_logs_info(env, monkeypatch, caplog):
    a, client, gw, store, order = env
    _chat_context_env(client, store, order, monkeypatch)
    big = [{"type": "blob", "data": "a" * 30_000}]
    meta = {"type": "chat"}
    client.session_contexts[C_SID] = {"context": big, "sourceMetadata": meta}
    with caplog.at_level(logging.INFO, logger="hermes_linear"):
        await a._enqueue_turn(chat_turn(), human=True)
        await a.wait_idle()
    recs = [r for r in caplog.records if "first context read" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    msg = recs[0].getMessage()
    assert msg.startswith(f"linear: chat session {C_SID} first context read; payload=")
    payload = msg.split("payload=", 1)[1]
    assert payload == json.dumps({"context": big, "sourceMetadata": meta}, default=str)[:20_000]
    assert len(payload) == 20_000
    # A later turn of the same session does not log it again.
    await complete(a, gw.events[-1])
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="hermes_linear"):
        await a._enqueue_turn(chat_turn(first_turn=False, activity_id="act-c2"), human=True)
        await a.wait_idle()
    assert not [r for r in caplog.records if "first context read" in r.getMessage()]


# ------------------------------------------------- document comments (RET-343)

DOC_ID = "4d3986b1-fc0b-42a9-99d7-bc5a7db39ede"
DOC_CONTENT = "e99e5230-53b2-46b6-b2ed-7f218b77996a"
DOC_COMMENT = "af26788f-0000-4000-8000-000000000001"
DOC_SLUG = "5f3e2a1b9c8d"
DOC_ACK = "Noted. RET-62 picks this up on its next turn."


def doc_comment(body="@hermestest `what do you think?`", cid=DOC_COMMENT):
    ev = copy.deepcopy(COMMENT_PLAIN)
    data = ev["data"]
    data.pop("issue", None)
    data.update({"id": cid, "body": body, "issueId": None, "parentId": None,
                 "quotedText": "the selected text", "documentContentId": DOC_CONTENT})
    return ev


@pytest.fixture
def doc_env(env, monkeypatch):
    from hermes_linear import router as router_mod
    monkeypatch.setattr(router_mod, "_PAYLOADS_LOGGED", set())  # a fresh process
    a, client, gw, store, order = env
    store.upsert_ticket(D_ISSUE, identifier="RET-62")
    store.set_mode(D_ISSUE, "delegated", 1)
    doc = {"id": DOC_ID, "title": "Probe doc", "url": None, "slug_id": DOC_SLUG,
           "content_id": DOC_CONTENT, "issue_id": D_ISSUE, "identifier": "RET-62"}
    client.documents[DOC_COMMENT] = doc
    client.documents["af26788f-second"] = doc
    return env


def doc_replies(client):
    return [c[1:] for c in client.calls if c[0] == "comment_create_on_document"]


async def test_document_mention_posts_ack_once(doc_env):
    a, client, gw, store, order = doc_env
    await deliver(a, doc_comment())
    assert doc_replies(client) == [(DOC_CONTENT, DOC_ACK, DOC_COMMENT)]
    (item,) = store.pending_context(D_ISSUE)
    assert (item.kind, item.field, item.document) == ("document", "mention", "Probe doc")
    assert gw.events == []  # no turn is started


async def test_document_plain_comment_posts_no_ack(doc_env):
    a, client, gw, store, order = doc_env
    await deliver(a, doc_comment("plain words"))
    assert doc_replies(client) == []
    assert [i.field for i in store.pending_context(D_ISSUE)] == ["comment"]


async def test_document_ack_failure_logged_nothing_else_breaks(doc_env, caplog):
    from hermes_linear.linear_client import LinearError
    a, client, gw, store, order = doc_env
    client.doc_reply_error = LinearError("secret detail", code="INPUT_ERROR")
    with caplog.at_level(logging.WARNING, logger="hermes_linear"):
        await deliver(a, doc_comment())
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1 and "INPUT_ERROR" in warns[0].getMessage()
    assert "secret detail" not in caplog.text
    assert [i.field for i in store.pending_context(D_ISSUE)] == ["mention"]
    # the worker goes on: the next event is still routed
    client.doc_reply_error = None
    await deliver(a, doc_comment(cid="af26788f-second"))
    assert len(doc_replies(client)) == 2
    assert len(store.pending_context(D_ISSUE)) == 2


async def test_document_lookup_failure_is_unknown_document(doc_env, caplog):
    a, client, gw, store, order = doc_env
    client.documents.clear()

    async def boom(comment_id):
        raise RuntimeError("secret detail")

    client.comment_document = boom
    with caplog.at_level(logging.WARNING, logger="hermes_linear"):
        await deliver(a, doc_comment())
    assert doc_replies(client) == [] and store.pending_context(D_ISSUE) == []
    assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text


async def test_first_document_comment_payload_logged_once(doc_env, caplog):
    a, client, gw, store, order = doc_env
    first = doc_comment("x" * 30_000)
    second = doc_comment("plain", cid="af26788f-second")
    with caplog.at_level(logging.INFO, logger="hermes_linear"):
        await deliver(a, first, second)
    full = [r for r in caplog.records if "payload=" in r.getMessage()]
    assert len(full) == 1 and full[0].levelno == logging.INFO
    payload = full[0].getMessage().split("payload=", 1)[1]
    assert payload == json.dumps(first, default=str)[:20_000]
    summary = [r for r in caplog.records if r.getMessage().startswith(
        "linear: document comment on document")]
    assert len(summary) == 1 and summary[0].levelno == logging.INFO
    msg = summary[0].getMessage()
    assert DOC_ID in msg and "create" in msg and D_ISSUE in msg
