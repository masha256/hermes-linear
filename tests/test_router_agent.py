"""Router tests: agent session events and ticket lifecycle (spec §6.1–6.4)."""

from __future__ import annotations

import copy
import dataclasses
import json
import logging

import pytest

from conftest import load_fixture
from hermes_linear.access import REFUSAL_TEXT
from hermes_linear.constants import DELEGATION_WAIT_S, PAYLOAD_LOG_CAP
from hermes_linear.models import (
    AwaitDelegation,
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
from hermes_linear.router import (
    CHAT_PREFIX,
    RouterContext,
    chat_chat_id,
    chat_header,
    chat_issue,
    task_ticket_text,
    message_id,
    route,
    ticket_chat_id,
    turn_header,
)
from hermes_linear.store import Store
from hermes_linear.uploads import Upload

APP = "00000000-0000-4000-8000-000000000001"
OTHER = "00000000-0000-4000-8000-000000000099"

MENTION = load_fixture("agent_created_mention")
DELEGATION = load_fixture("agent_created_delegation")
PROMPTED = load_fixture("agent_prompted_reply")
ISSUE_DELEGATED = load_fixture("issue_update_delegated")

M_ISSUE = MENTION["agentSession"]["issueId"]
M_SID = MENTION["agentSession"]["id"]
M_ROOT = MENTION["agentSession"]["commentId"]
D_ISSUE = DELEGATION["agentSession"]["issueId"]
D_SID = DELEGATION["agentSession"]["id"]
D_ROOT = DELEGATION["agentSession"]["commentId"]


async def _yes(_uid):
    return True


async def _no(_uid):
    return False


@pytest.fixture
def store():
    s = Store.open(":memory:")
    yield s
    s.close()


@pytest.fixture
def ctx(store):
    return RouterContext(store=store, app_user_id=APP, allowed=_yes)


def _turns(decisions):
    return [d for d in decisions if isinstance(d, StartTurn)]


# ------------------------------------------------------------------ helpers


def test_key_helpers():
    assert ticket_chat_id("I", 3) == "I:3"
    assert turn_header("RET-1", "C1", "Ann") == "[Linear RET-1 · thread C1 · Ann]"
    assert message_id("S", "A") == "S:A"


# ------------------------------------------------------------------ created


async def test_mention_untouched_starts_thread_session(ctx, store):
    out = await route(copy.deepcopy(MENTION), ctx)
    assert len(out) == 2
    mode, turn = out
    assert mode == SetMode(issue_id=M_ISSUE, mode="mention", generation=0)
    assert isinstance(turn, StartTurn)
    assert turn.chat_id == M_ISSUE
    assert turn.thread_id == M_SID
    assert turn.first_turn is True
    assert turn.agent_session_id == M_SID
    assert turn.activity_id == MENTION["agentActivity"]["id"]
    assert turn.issue_id == M_ISSUE
    assert turn.user_id == MENTION["agentSession"]["creatorId"]
    assert turn.user_name == "Test User"
    assert turn.ack == "On it"
    assert turn.text.startswith(turn_header("RET-61", M_ROOT, "Test User"))
    assert MENTION["promptContext"] in turn.text
    # session recorded, ticket placeholder filled from the payload
    row = store.session(M_SID)
    assert row.kind == "mention" and row.root_comment_id == M_ROOT
    t = store.ticket(M_ISSUE)
    assert t.identifier == "RET-61"
    assert t.team_id == MENTION["agentSession"]["issue"]["teamId"]


async def test_fresh_delegation_starts_ticket_session(ctx, store):
    out = await route(copy.deepcopy(DELEGATION), ctx)
    assert out[0] == SetMode(issue_id=D_ISSUE, mode="delegated", generation=1)
    (turn,) = _turns(out)
    assert turn.chat_id == f"{D_ISSUE}:1"
    assert turn.thread_id is None
    assert turn.first_turn is True
    assert turn.text.startswith(turn_header("RET-62", D_ROOT, "Test User"))
    assert DELEGATION["promptContext"] in turn.text
    assert store.session(D_SID).kind == "delegation"


async def test_delegation_created_after_issue_update_keeps_generation(ctx, store):
    store.set_mode(D_ISSUE, "delegated", 4)
    out = await route(copy.deepcopy(DELEGATION), ctx)
    assert out[0] == SetMode(issue_id=D_ISSUE, mode="delegated", generation=4)
    assert _turns(out)[0].chat_id == f"{D_ISSUE}:4"


async def test_mention_on_delegated_joins_ticket(ctx, store):
    store.set_mode(M_ISSUE, "delegated", 2)
    out = await route(copy.deepcopy(MENTION), ctx)
    assert not any(isinstance(d, SetMode) for d in out)
    (turn,) = _turns(out)
    assert turn.chat_id == f"{M_ISSUE}:2"
    assert turn.thread_id is None
    assert turn.first_turn is False
    assert "<primary-directive-thread" in turn.text
    assert "</primary-directive-thread>" in turn.text
    assert "<user-request>" in turn.text
    assert "<issue" not in turn.text
    assert turn.text.startswith(turn_header("RET-61", M_ROOT, "Test User"))


async def test_plugin_created_session_created_ignored(ctx, store):
    store.record_session(D_SID, D_ISSUE, D_ROOT, "plugin", plugin_created=True)
    assert await route(copy.deepcopy(DELEGATION), ctx) == [Ignore("plugin-created")]


async def test_plugin_created_matched_by_root_comment(ctx, store):
    # adapter recorded its own session under a provisional id before the webhook
    store.record_session("provisional", M_ISSUE, M_ROOT, "comment", plugin_created=True)
    assert await route(copy.deepcopy(MENTION), ctx) == [Ignore("plugin-created")]


async def test_denied_actor_refused(store):
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no)
    assert await route(copy.deepcopy(MENTION), ctx) == [Refuse(M_SID, REFUSAL_TEXT)]
    assert await route(copy.deepcopy(PROMPTED), ctx) == [Refuse(M_SID, REFUSAL_TEXT)]


async def test_allowed_receives_actor_id(store):
    seen = []

    async def allowed(uid):
        seen.append(uid)
        return True

    ctx = RouterContext(store=store, app_user_id=APP, allowed=allowed)
    await route(copy.deepcopy(MENTION), ctx)
    await route(copy.deepcopy(PROMPTED), ctx)
    assert seen == [MENTION["agentSession"]["creatorId"], PROMPTED["agentActivity"]["userId"]]


async def test_missing_actor_refused(ctx):
    ev = copy.deepcopy(PROMPTED)
    ev["agentActivity"].pop("userId")
    ev["agentActivity"].pop("user")
    assert await route(ev, ctx) == [Refuse(M_SID, REFUSAL_TEXT)]


# ----------------------------------------------------------------- prompted


async def test_prompted_routes_to_mapped_session(ctx, store):
    await route(copy.deepcopy(MENTION), ctx)
    out = await route(copy.deepcopy(PROMPTED), ctx)
    (turn,) = out
    assert isinstance(turn, StartTurn)
    assert turn.chat_id == M_ISSUE and turn.thread_id == M_SID
    assert turn.first_turn is False
    assert turn.activity_id == PROMPTED["agentActivity"]["id"]
    assert turn.text == (
        turn_header("RET-61", M_ROOT, "Test User") + "\n\n" + "second reply in thread"
    )


async def test_prompted_on_delegation_session_uses_ticket_key(ctx, store):
    store.record_session(M_SID, M_ISSUE, M_ROOT, "delegation")
    store.set_mode(M_ISSUE, "delegated", 3)
    (turn,) = await route(copy.deepcopy(PROMPTED), ctx)
    assert turn.chat_id == f"{M_ISSUE}:3" and turn.thread_id is None
    assert store.session(M_SID).kind == "delegation"  # prompted must not re-kind


async def test_prompted_stop_signal_interrupts(ctx, store):
    await route(copy.deepcopy(MENTION), ctx)
    ev = copy.deepcopy(PROMPTED)
    ev["agentActivity"]["signal"] = "stop"
    assert await route(ev, ctx) == [Interrupt(M_SID)]


# ------------------------------------------------- dismissal (RET-308 §5.1)

SENTINEL = "SECRET-BODY-SENTINEL-308"


@pytest.mark.parametrize("action", ["updated", "dismissed", "removed", None])
async def test_other_action_dismisses_and_warns_keys_only(ctx, store, caplog, action):
    ev = copy.deepcopy(PROMPTED)
    ev["action"] = action
    ev["agentSession"]["dismissedAt"] = "2026-12-14T10:00:00.000Z"
    ev["agentSession"]["summary"] = SENTINEL
    ev["agentActivity"]["content"]["body"] = SENTINEL
    with caplog.at_level("WARNING", logger="hermes_linear.router"):
        out = await route(ev, ctx)
    assert out == [Interrupt(M_SID)]  # R20: stopped like Stop
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert repr(action) in msg
    assert repr(sorted(ev["agentSession"])) in msg
    assert repr(sorted(ev["agentActivity"])) in msg
    assert SENTINEL not in caplog.text
    assert store.session(M_SID) is None  # nothing recorded for a dismissal


@pytest.mark.parametrize("action", ["updated", "dismissed", None])
@pytest.mark.parametrize("dismissed_at", ["absent", None, ""])
async def test_other_action_without_dismissed_at_is_ignored(ctx, store, caplog, action,
                                                           dismissed_at):
    """R14: an unknown action stops the session only when ``dismissedAt`` is set."""
    ev = copy.deepcopy(PROMPTED)
    ev["action"] = action
    if dismissed_at != "absent":
        ev["agentSession"]["dismissedAt"] = dismissed_at
    ev["agentActivity"]["content"]["body"] = SENTINEL
    with caplog.at_level("WARNING", logger="hermes_linear.router"):
        out = await route(ev, ctx)
    assert len(out) == 1 and isinstance(out[0], Ignore), out
    assert not any(isinstance(d, Interrupt) for d in out)
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert repr(action) in msg
    assert repr(sorted(ev["agentSession"])) in msg
    assert repr(sorted(ev["agentActivity"])) in msg
    assert SENTINEL not in caplog.text
    assert store.session(M_SID) is None


async def test_other_action_without_activity_uses_session_id(ctx, caplog):
    ev = {"type": "AgentSessionEvent", "action": "updated",
          "agentSession": {"id": "s-x", "issueId": "i-x",
                           "dismissedAt": "2026-12-14T10:00:00.000Z"}}
    with caplog.at_level("WARNING", logger="hermes_linear.router"):
        assert await route(ev, ctx) == [Interrupt("s-x")]
    assert "[]" in caplog.text  # agentActivity keys: none


async def test_other_action_without_session_id_ignored(ctx):
    ev = {"type": "AgentSessionEvent", "action": "updated", "agentSession": {}}
    out = await route(ev, ctx)
    assert len(out) == 1 and isinstance(out[0], Ignore)


@pytest.mark.parametrize("fixture", ["mention", "delegation", "prompted"])
async def test_dismissed_session_interrupts_instead_of_turn(ctx, store, fixture):
    ev = copy.deepcopy({"mention": MENTION, "delegation": DELEGATION,
                        "prompted": PROMPTED}[fixture])
    ev["agentSession"]["dismissedAt"] = "2026-12-14T10:00:00.000Z"
    sid = ev["agentSession"]["id"]
    assert await route(ev, ctx) == [Interrupt(sid)]


@pytest.mark.parametrize("fixture", ["mention", "prompted"])
async def test_dismissed_session_prompt_warns_once(ctx, store, caplog, fixture):
    """R17/R20: a created/prompted event on a dismissed session is stopped like Stop:
    one WARNING with the sid and the action, no content."""
    ev = copy.deepcopy({"mention": MENTION, "prompted": PROMPTED}[fixture])
    ev["agentSession"]["dismissedAt"] = "2026-12-14T10:00:00.000Z"
    ev["agentSession"]["summary"] = SENTINEL
    if "agentActivity" in ev:
        ev["agentActivity"]["content"]["body"] = SENTINEL
    sid = ev["agentSession"]["id"]
    with caplog.at_level("WARNING", logger="hermes_linear.router"):
        assert await route(ev, ctx) == [Interrupt(sid)]
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1
    msg = warnings[0].getMessage()
    assert sid in msg and ev["action"] in msg
    assert SENTINEL not in caplog.text


@pytest.mark.parametrize("dismissed_at", ["2026-12-14T10:00:00.000Z", None])
async def test_stop_signal_takes_the_stop_path_even_when_dismissed(ctx, store, caplog,
                                                                   dismissed_at):
    """R20 (live test 2026-12-16): archiving a running session or removing the delegate
    sends a ``prompted`` stop signal with ``dismissedAt`` set. It is a Stop press: checked
    before the dismissedAt rule, no dismissal WARNING."""
    await route(copy.deepcopy(MENTION), ctx)
    ev = copy.deepcopy(PROMPTED)
    ev["agentActivity"]["signal"] = "stop"
    ev["agentActivity"]["content"]["body"] = "stop"
    ev["agentSession"]["dismissedAt"] = dismissed_at
    with caplog.at_level("WARNING", logger="hermes_linear.router"):
        assert await route(ev, ctx) == [Interrupt(M_SID)]
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_interrupt_has_no_dismissed_field():
    """R20 removed the silent-dismissal flag; R21 added ``quiet`` (un-delegation only)."""
    import dataclasses
    assert [f.name for f in dataclasses.fields(Interrupt)] == [
        "agent_session_id", "only_if_busy", "quiet"]
    assert Interrupt("s").quiet is False


async def test_dismissed_at_null_is_not_a_dismissal(ctx):
    ev = copy.deepcopy(MENTION)
    ev["agentSession"]["dismissedAt"] = None
    assert len(_turns(await route(ev, ctx))) == 1


async def test_prompted_with_pending_control_resolves(ctx, store):
    await route(copy.deepcopy(MENTION), ctx)
    store.put_control("req-1", "clarify", M_SID, 1, ["a", "b"])
    out = await route(copy.deepcopy(PROMPTED), ctx)
    assert out == [
        ResolveControl(
            agent_session_id=M_SID,
            request_id="req-1",
            kind="clarify",
            actor_id=PROMPTED["agentActivity"]["userId"],
            answer="second reply in thread",
            state="live",
            user_name=PROMPTED["agentActivity"]["user"]["name"],
            activity_id=PROMPTED["agentActivity"]["id"],
        )
    ]


async def test_prompted_with_pending_row_carries_state(ctx, store):
    await route(copy.deepcopy(MENTION), ctx)
    store.put_control("req-1", "clarify", M_SID, 1, ["a", "b"])
    store.mark_control_pending("req-1", M_ISSUE)
    (out,) = await route(copy.deepcopy(PROMPTED), ctx)
    assert isinstance(out, ResolveControl)
    assert (out.state, out.user_name, out.activity_id) == (
        "pending", "Test User", PROMPTED["agentActivity"]["id"])


async def test_chat_id_stable_across_store_reopen(tmp_path):
    path = tmp_path / "state.db"
    s1 = Store.open(path)
    s1.record_session(M_SID, M_ISSUE, M_ROOT, "delegation")
    s1.set_mode(M_ISSUE, "delegated", 2)
    (t1,) = await route(copy.deepcopy(PROMPTED), RouterContext(s1, APP, _yes))
    s1.close()
    s2 = Store.open(path)
    (t2,) = await route(copy.deepcopy(PROMPTED), RouterContext(s2, APP, _yes))
    s2.close()
    assert (t1.chat_id, t1.thread_id) == (t2.chat_id, t2.thread_id) == (f"{M_ISSUE}:2", None)


async def test_chat_id_stable_across_store_reopen_mention(tmp_path):
    path = tmp_path / "state.db"
    s1 = Store.open(path)
    (_, t1) = await route(copy.deepcopy(MENTION), RouterContext(s1, APP, _yes))
    s1.close()
    s2 = Store.open(path)
    (t2,) = await route(copy.deepcopy(PROMPTED), RouterContext(s2, APP, _yes))
    s2.close()
    assert (t1.chat_id, t1.thread_id) == (t2.chat_id, t2.thread_id) == (M_ISSUE, M_SID)


# -------------------------------------------------------------- Issue update


def _delegate_event(old, new, state_type="unstarted"):
    ev = copy.deepcopy(ISSUE_DELEGATED)
    ev["updatedFrom"]["delegateId"] = old
    if new is None:
        ev["data"].pop("delegateId", None)
        ev["data"].pop("delegate", None)
    else:
        ev["data"]["delegateId"] = new
    ev["data"]["state"]["type"] = state_type
    return ev


ISSUE = ISSUE_DELEGATED["data"]["id"]


async def test_delegate_change_without_created_awaits(ctx, store):
    out = await route(copy.deepcopy(ISSUE_DELEGATED), ctx)
    assert out == [
        SetMode(issue_id=ISSUE, mode="delegated", generation=1),
        AwaitDelegation(issue_id=ISSUE, deadline_s=DELEGATION_WAIT_S),
    ]
    assert DELEGATION_WAIT_S == 5
    # ticket row and name caches filled from the payload
    t = store.ticket(ISSUE)
    assert t.project_id == ISSUE_DELEGATED["data"]["projectId"]
    assert t.state_type == "unstarted"
    assert store.state_name(ISSUE_DELEGATED["data"]["stateId"]) == "Todo"


async def test_delegate_change_when_already_delegated_ignored(ctx, store):
    # the `created` arrived first and its SetMode was applied
    store.set_mode(ISSUE, "delegated", 1)
    out = await route(copy.deepcopy(ISSUE_DELEGATED), ctx)
    assert not any(isinstance(d, (SetMode, AwaitDelegation)) for d in out)


async def test_undelegate_interrupts_and_untouches(ctx, store):
    store.set_mode(ISSUE, "delegated", 2)
    store.record_session("s1", ISSUE, "c1", "delegation")
    store.record_session("s2", ISSUE, "c2", "mention")
    store.record_session("elsewhere", "other-issue", "c3", "mention")
    out = await route(_delegate_event(APP, None), ctx)
    assert out[-1] == SetMode(issue_id=ISSUE, mode="untouched", generation=2)
    assert sorted(d.agent_session_id for d in out[:-1]) == ["s1", "s2"]
    assert all(isinstance(d, Interrupt) for d in out[:-1])
    # RET-308 §5.2: only busy sessions are stopped; the adapter checks the engine. They stop
    # QUIETLY: Linear's own stop signal follows and gets the one "Stopped." (R21).
    assert all(d == Interrupt(d.agent_session_id, only_if_busy=True, quiet=True)
               for d in out[:-1])


async def test_undelegate_to_other_user(ctx, store):
    store.set_mode(ISSUE, "delegated", 1)
    out = await route(_delegate_event(APP, OTHER), ctx)
    assert out == [SetMode(issue_id=ISSUE, mode="untouched", generation=1)]


async def test_redelegate_done_bumps_generation(ctx, store):
    store.set_mode(ISSUE, "delegated", 2)
    store.set_mode(ISSUE, "untouched")
    out = await route(_delegate_event(None, APP, "completed"), ctx)
    assert out[0] == SetMode(issue_id=ISSUE, mode="delegated", generation=3)
    assert isinstance(out[1], AwaitDelegation)


async def test_redelegate_canceled_bumps_generation(ctx, store):
    store.set_mode(ISSUE, "delegated", 2)
    store.set_mode(ISSUE, "untouched")
    out = await route(_delegate_event(OTHER, APP, "canceled"), ctx)
    assert out[0].generation == 3


async def test_redelegate_open_keeps_generation(ctx, store):
    store.set_mode(ISSUE, "delegated", 2)
    store.set_mode(ISSUE, "untouched")
    out = await route(_delegate_event(None, APP, "started"), ctx)
    assert out[0] == SetMode(issue_id=ISSUE, mode="delegated", generation=2)


async def test_issue_update_without_delegate_change_is_empty(ctx, store):
    ev = copy.deepcopy(ISSUE_DELEGATED)
    ev["updatedFrom"].pop("delegateId")
    # Untouched ticket: the remaining (assignee) edit is not context (Task 8).
    assert await route(ev, ctx) == [Ignore("not delegated")]


async def test_issue_update_caches_labels(ctx, store):
    ev = copy.deepcopy(ISSUE_DELEGATED)
    ev["updatedFrom"].pop("delegateId")
    ev["data"]["labels"] = [{"id": "L1", "name": "bug", "color": "#f00"}]
    await route(ev, ctx)
    assert store.label_name("L1") == "bug"


async def test_unknown_type_ignored(ctx):
    assert await route({"type": "Reaction", "action": "create"}, ctx) == [
        Ignore("unhandled type")
    ]


# ------------------------------------------------- review fixes (round 1)


async def test_root_comment_match_records_real_session_id(ctx, store):
    store.record_session("provisional", M_ISSUE, M_ROOT, "comment", plugin_created=True)
    assert await route(copy.deepcopy(MENTION), ctx) == [Ignore("plugin-created")]
    row = store.session(M_SID)
    assert row is not None
    assert row.plugin_created
    assert (row.issue_id, row.root_comment_id, row.kind) == (M_ISSUE, M_ROOT, "comment")


def _no_await(out):
    return not any(isinstance(d, (SetMode, AwaitDelegation)) for d in out)


async def test_denied_delegator_no_await(store):
    seen = []

    async def allowed(uid):
        seen.append(uid)
        return False

    ctx = RouterContext(store=store, app_user_id=APP, allowed=allowed)
    out = await route(copy.deepcopy(ISSUE_DELEGATED), ctx)
    assert out == [Ignore("denied delegator")]
    assert seen == [ISSUE_DELEGATED["actor"]["id"]]
    assert store.ticket(ISSUE).mode != "delegated"


async def test_bot_delegator_no_await(ctx):
    ev = copy.deepcopy(ISSUE_DELEGATED)
    ev["botActor"] = {"id": "bot-1", "type": "workflow", "name": "Triage rule"}
    assert await route(ev, ctx) == [Ignore("denied delegator")]
    ev = copy.deepcopy(ISSUE_DELEGATED)
    ev["actor"]["type"] = "integration"
    assert await route(ev, ctx) == [Ignore("denied delegator")]


async def test_bot_created_issue_human_delegator_allowed(ctx):
    # Issue data.botActor is the issue's creator, not the delegator.
    ev = copy.deepcopy(ISSUE_DELEGATED)
    ev["data"]["botActor"] = {"id": "bot-1", "type": "workflow", "name": "Triage rule"}
    out = await route(ev, ctx)
    assert isinstance(out[0], SetMode) and out[0].mode == "delegated"


async def test_missing_actor_delegator_no_await(ctx):
    ev = copy.deepcopy(ISSUE_DELEGATED)
    ev.pop("actor")
    out = await route(ev, ctx)
    assert out == [Ignore("denied delegator")] and _no_await(out)


async def test_denied_undelegate_still_interrupts(store):
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no)
    store.set_mode(ISSUE, "delegated", 1)
    store.record_session("s1", ISSUE, "c1", "delegation")
    out = await route(_delegate_event(APP, None), ctx)
    assert out == [Interrupt("s1", only_if_busy=True, quiet=True),
                   SetMode(issue_id=ISSUE, mode="untouched", generation=1)]


# ------------------------------------------------- task sub-tickets (RET-107)


def _task_ctx(store, parent="RET-94"):
    seen = []

    async def task_parent(issue_id, title):
        seen.append((issue_id, title))
        return parent

    return RouterContext(store=store, app_user_id=APP, allowed=_yes, task_parent=task_parent), seen


def test_task_ticket_text():
    assert task_ticket_text("RET-94") == (
        "This is a task of RET-94; work on it continues in RET-94's session.")


async def test_delegated_task_ticket_replies_without_a_turn(store):
    ctx, seen = _task_ctx(store)
    ev = copy.deepcopy(DELEGATION)
    ev["agentSession"]["issue"]["title"] = "T3 · Gamma"
    out = await route(ev, ctx)
    assert out == [Reply(D_SID, D_ISSUE, task_ticket_text("RET-94"))]
    assert seen == [(D_ISSUE, "T3 · Gamma")]
    assert store.ticket(D_ISSUE).mode != "delegated"


async def test_delegated_task_ticket_denied_user_still_refused(store):
    ctx, seen = _task_ctx(store)
    ctx.allowed = _no
    out = await route(copy.deepcopy(DELEGATION), ctx)
    assert [type(d) for d in out] == [Refuse] and seen == []


async def test_mention_on_task_ticket_unaffected(store):
    ctx, seen = _task_ctx(store)
    out = await route(copy.deepcopy(MENTION), ctx)
    assert _turns(out) and seen == []


async def test_not_a_task_ticket_delegates_normally(store):
    ctx, seen = _task_ctx(store, parent=None)  # e.g. a human-created `T1 ·` child
    out = await route(copy.deepcopy(DELEGATION), ctx)
    assert isinstance(out[0], SetMode) and _turns(out) and len(seen) == 1


async def test_prompt_in_declined_task_session_replies_again(store):
    ctx, seen = _task_ctx(store)
    ev = copy.deepcopy(DELEGATION)
    await route(ev, ctx)  # declined: the session row exists, the ticket is not delegated
    p = copy.deepcopy(PROMPTED)
    p["agentSession"]["id"] = D_SID
    p["agentSession"]["issueId"] = D_ISSUE
    p["agentSession"]["issue"]["id"] = D_ISSUE
    p["agentActivity"]["agentSessionId"] = D_SID
    out = await route(p, ctx)
    assert out == [Reply(D_SID, D_ISSUE, task_ticket_text("RET-94"))] and len(seen) == 2


async def test_prompt_in_delegated_session_not_checked(store):
    ctx, seen = _task_ctx(store)
    ctx.task_parent = None
    out = await route(copy.deepcopy(DELEGATION), ctx)  # delegated normally
    assert out[0] == SetMode(D_ISSUE, "delegated", 1)
    store.set_mode(D_ISSUE, "delegated", 1)  # as the adapter applies it
    ctx2, seen = _task_ctx(store)
    p = copy.deepcopy(PROMPTED)
    p["agentSession"]["id"] = D_SID
    p["agentSession"]["issueId"] = D_ISSUE
    p["agentSession"]["issue"]["id"] = D_ISSUE
    p["agentActivity"]["agentSessionId"] = D_SID
    assert _turns(await route(p, ctx2)) and seen == []


async def test_delegate_change_on_task_ticket_awaits_decline_only(store):
    ctx, seen = _task_ctx(store)
    ev = copy.deepcopy(ISSUE_DELEGATED)
    ev["data"]["title"] = "T1 · Alpha"
    out = await route(ev, ctx)
    assert out == [AwaitDelegation(ISSUE, DELEGATION_WAIT_S,
                                   decline=task_ticket_text("RET-94"))]
    assert seen == [(ISSUE, "T1 · Alpha")]
    assert store.ticket(ISSUE).mode != "delegated"


async def test_delegate_change_not_a_task_ticket_unchanged(store):
    ctx, _seen = _task_ctx(store, parent=None)
    out = await route(copy.deepcopy(ISSUE_DELEGATED), ctx)
    assert out == [SetMode(ISSUE, "delegated", 1), AwaitDelegation(ISSUE, DELEGATION_WAIT_S)]


# --------------------------------------------- session title (RET-308 §2)


def _titles(out):
    return [d for d in out if isinstance(d, SetTitle)]


async def test_delegation_created_emits_set_title(ctx, store):
    ev = copy.deepcopy(DELEGATION)
    ev["agentSession"]["issue"]["identifier"] = "RET-9"
    ev["agentSession"]["issue"]["title"] = "Fix it"
    out = await route(ev, ctx)
    assert isinstance(out[0], SetMode) and len(_turns(out)) == 1
    assert out[-1] == SetTitle(D_SID, "RET-9 · Fix it")
    assert len(_titles(out)) == 1


async def test_delegation_title_identifier_falls_back_to_ticket(ctx, store):
    store.upsert_ticket(D_ISSUE, identifier="RET-7")
    ev = copy.deepcopy(DELEGATION)
    del ev["agentSession"]["issue"]["identifier"]
    ev["agentSession"]["issue"]["title"] = "Fix  it\nnow"
    out = await route(ev, ctx)
    assert out[-1] == SetTitle(D_SID, "RET-7 · Fix it now")


async def test_mention_created_no_set_title(ctx, store):
    assert _titles(await route(copy.deepcopy(MENTION), ctx)) == []
    store.set_mode(M_ISSUE, "delegated", 2)  # a mention joining a delegated ticket
    assert _titles(await route(copy.deepcopy(MENTION), ctx)) == []


async def test_prompted_no_set_title(ctx, store):
    store.record_session(M_SID, M_ISSUE, M_ROOT, "delegation")
    store.set_mode(M_ISSUE, "delegated", 1)
    out = await route(copy.deepcopy(PROMPTED), ctx)
    assert _turns(out) and _titles(out) == []


async def test_declined_task_ticket_no_set_title(store):
    ctx, _seen = _task_ctx(store)
    out = await route(copy.deepcopy(DELEGATION), ctx)
    assert [type(d) for d in out] == [Reply]


@pytest.mark.parametrize("title", [None, "", "  \n "])
async def test_created_without_issue_title_no_set_title(ctx, store, title):
    ev = copy.deepcopy(DELEGATION)
    if title is None:
        del ev["agentSession"]["issue"]["title"]
    else:
        ev["agentSession"]["issue"]["title"] = title
    out = await route(ev, ctx)
    assert _turns(out) and _titles(out) == []


# ------------------------------------------- RET-309: agent sessions with no issue (chats)


C_SID = "abcdef12-0000-4000-8000-0000000000c1"
C_PROMPT = "hello from the Workbench chat"


def _chat(src: dict, *, sid: str = C_SID) -> dict:
    """``src`` as an issueless (chat) event: no ``issue``/``issueId``, author Mike."""
    ev = copy.deepcopy(src)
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
    return ev


def _chat_created(**kw) -> dict:
    ev = _chat(MENTION, **kw)
    ev["promptContext"] = C_PROMPT
    return ev


def _chat_prompted(body: str = "a follow-up", **kw) -> dict:
    ev = _chat(PROMPTED, **kw)
    ev["agentActivity"]["content"]["body"] = body
    return ev


def _ticket_count(store) -> int:
    return store._one("SELECT COUNT(*) AS n FROM tickets")["n"]


def test_chat_issue_helper():
    assert chat_issue("chat:abc") is None
    assert chat_issue("i1:2") == "i1"
    assert chat_issue("i1") == "i1"
    assert chat_issue(None) is None
    assert chat_issue("") is None
    assert chat_chat_id("abc") == "chat:abc" == CHAT_PREFIX + "abc"
    assert chat_header("abc", "Mike") == "[Linear chat · session abc · Mike]"


async def test_chat_created_starts_turn(ctx, store):
    ev = _chat_created()
    out = await route(ev, ctx)
    assert [type(d) for d in out] == [StartTurn]
    (turn,) = out
    assert turn.issue_id is None
    assert turn.chat_id == f"chat:{C_SID}"
    assert turn.thread_id is None
    assert turn.first_turn is True
    assert turn.agent_session_id == C_SID
    assert turn.activity_id == ev["agentActivity"]["id"]
    assert turn.user_id == ev["agentSession"]["creatorId"]
    assert turn.user_name == "Mike"
    assert turn.text == f"[Linear chat · session {C_SID} · Mike]\n\n{C_PROMPT}"
    row = store.session(C_SID)
    assert row.kind == "chat" and row.issue_id is None
    assert _ticket_count(store) == 0


async def test_chat_created_without_prompt_context_uses_activity_body(ctx):
    header = f"[Linear chat · session {C_SID} · Mike]\n\n"
    ev = _chat_created()
    del ev["promptContext"]
    (turn,) = await route(ev, ctx)
    assert turn.text == header + ev["agentActivity"]["content"]["body"]

    ev = _chat_created(sid="chat-2")
    ev["promptContext"] = ""
    ev["agentActivity"]["content"]["body"] = ""
    ev["agentSession"]["comment"]["body"] = "the comment body"
    (turn,) = await route(ev, ctx)
    assert turn.text == "[Linear chat · session chat-2 · Mike]\n\nthe comment body"

    ev = _chat_created(sid="chat-3")
    ev["promptContext"] = None
    del ev["agentActivity"]["content"]
    ev["agentSession"]["comment"] = None
    (turn,) = await route(ev, ctx)
    assert turn.text == "[Linear chat · session chat-3 · Mike]\n\n"


async def test_chat_prompted_starts_turn(ctx, store):
    await route(_chat_created(), ctx)
    ev = _chat_prompted("what about RET-12?")
    out = await route(ev, ctx)
    assert [type(d) for d in out] == [StartTurn]
    (turn,) = out
    assert (turn.issue_id, turn.chat_id, turn.thread_id) == (None, f"chat:{C_SID}", None)
    assert turn.first_turn is False
    assert turn.user_id == ev["agentActivity"]["userId"]
    assert turn.text == f"[Linear chat · session {C_SID} · Mike]\n\nwhat about RET-12?"
    assert store.session(C_SID).kind == "chat"


async def test_prompted_unknown_chat_routes_as_chat(ctx, store):
    assert store.session(C_SID) is None
    out = await route(_chat_prompted("what about RET-12?"), ctx)
    (turn,) = out
    assert (turn.issue_id, turn.chat_id, turn.thread_id) == (None, f"chat:{C_SID}", None)
    assert turn.first_turn is False
    assert turn.text == f"[Linear chat · session {C_SID} · Mike]\n\nwhat about RET-12?"
    row = store.session(C_SID)
    assert row.kind == "chat" and row.issue_id is None
    assert _ticket_count(store) == 0


async def test_chat_refused_actor(store):
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no)
    assert await route(_chat_created(), ctx) == [Refuse(C_SID, REFUSAL_TEXT)]
    assert await route(_chat_prompted(), ctx) == [Refuse(C_SID, REFUSAL_TEXT)]
    ev = _chat_created(sid="no-actor")
    del ev["agentSession"]["creatorId"]
    del ev["agentSession"]["creator"]["id"]
    ctx_yes = RouterContext(store=store, app_user_id=APP, allowed=_yes)
    assert await route(ev, ctx_yes) == [Refuse("no-actor", REFUSAL_TEXT)]


async def test_chat_stop_and_dismissal(ctx):
    await route(_chat_created(), ctx)
    ev = _chat_prompted("")
    ev["agentActivity"]["signal"] = "stop"
    assert await route(ev, ctx) == [Interrupt(C_SID)]
    ev = _chat_prompted("more")
    ev["agentSession"]["dismissedAt"] = "2026-12-15T10:00:00Z"
    assert await route(ev, ctx) == [Interrupt(C_SID)]


async def test_chat_select_answer(ctx, store):
    await route(_chat_created(), ctx)
    store.put_control("req-1", "approval", C_SID, 1, ["Allow once", "Deny"])
    ev = _chat_prompted("Allow once")
    assert await route(ev, ctx) == [
        ResolveControl(
            agent_session_id=C_SID,
            request_id="req-1",
            kind="approval",
            actor_id=ev["agentActivity"]["userId"],
            answer="Allow once",
            state="live",
            user_name="Mike",
            activity_id=ev["agentActivity"]["id"],
        )
    ]


async def test_chat_no_ticket_side_effects(store):
    seen: list = []

    async def parent(issue_id, title):
        seen.append(issue_id)
        return "RET-1"

    ctx = RouterContext(store=store, app_user_id=APP, allowed=_yes, task_parent=parent)
    outs = [await route(_chat_created(), ctx), await route(_chat_prompted(), ctx),
            await route(_chat_prompted(sid="other"), ctx)]
    banned = (SetMode, SetTitle, AwaitDelegation, LinkPR, Reply)
    assert all(not isinstance(d, banned) for out in outs for d in out)
    assert all([type(d) for d in out] == [StartTurn] for out in outs)
    assert seen == []  # RET-107 task-ticket check never runs for a chat
    assert _ticket_count(store) == 0


async def test_chat_created_logs_payload_info(ctx, caplog):
    ev = _chat_created()
    ev["promptContext"] = "x" * 30_000
    with caplog.at_level(logging.INFO, logger="hermes_linear.router"):
        await route(ev, ctx)
    recs = [r for r in caplog.records
            if f"chat session {C_SID} created (no issue)" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    msg = recs[0].getMessage()
    assert msg.startswith(f"linear: chat session {C_SID} created (no issue); payload=")
    payload = msg.split("payload=", 1)[1]
    assert len(payload) == 20_000
    assert payload == json.dumps(ev, default=str)[:20_000]
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="hermes_linear.router"):
        await route(_chat_prompted(), ctx)  # prompted: no payload line
    assert not [r for r in caplog.records if "created (no issue)" in r.getMessage()]


async def test_chat_refused_created_still_logs_payload(store, caplog):
    # Ruling R3: the created payload is logged before the actor check.
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no)
    ev = _chat_created()
    with caplog.at_level(logging.INFO, logger="hermes_linear.router"):
        out = await route(ev, ctx)
    assert out == [Refuse(C_SID, REFUSAL_TEXT)]
    recs = [r for r in caplog.records
            if f"chat session {C_SID} created (no issue)" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    assert recs[0].getMessage().split("payload=", 1)[1] == json.dumps(ev, default=str)


async def test_issueless_prompted_on_delegation_row_keeps_ticket(ctx, store):
    # Ruling R4: a stored ticket session is not a chat; its row is never rewritten.
    await route(copy.deepcopy(DELEGATION), ctx)
    before = store.ticket(D_ISSUE)
    out = await route(_chat_prompted("still on it?", sid=D_SID), ctx)
    (turn,) = _turns(out)
    assert all(not isinstance(d, Refuse) for d in out)
    assert turn.issue_id == D_ISSUE
    # The router never applies SetMode itself; the key uses max(generation, 1).
    gen = max(before.generation, 1)
    assert (turn.chat_id, turn.thread_id) == (ticket_chat_id(D_ISSUE, gen), None)
    assert not turn.chat_id.startswith(CHAT_PREFIX)
    assert turn.text.startswith(f"[Linear {before.identifier} · thread ")
    assert turn.text.endswith("\n\nstill on it?")
    row = store.session(D_SID)
    assert (row.kind, row.issue_id) == ("delegation", D_ISSUE)
    after = store.ticket(D_ISSUE)
    assert (after.identifier, after.team_id) == (before.identifier, before.team_id)
    assert _ticket_count(store) == 1


async def test_issueless_prompted_on_mention_row_keeps_ticket(ctx, store):
    await route(copy.deepcopy(MENTION), ctx)
    before = store.ticket(M_ISSUE)
    out = await route(_chat_prompted("and this?", sid=M_SID), ctx)
    (turn,) = _turns(out)
    assert turn.issue_id == M_ISSUE
    assert (turn.chat_id, turn.thread_id) == (M_ISSUE, M_SID)
    assert turn.text.startswith(f"[Linear {before.identifier} · thread ")
    row = store.session(M_SID)
    assert (row.kind, row.issue_id) == ("mention", M_ISSUE)
    after = store.ticket(M_ISSUE)
    assert (after.identifier, after.team_id) == (before.identifier, before.team_id)


async def test_no_session_id_warns(ctx, caplog):
    ev = _chat_created()
    del ev["agentSession"]["id"]
    del ev["agentActivity"]["agentSessionId"]
    with caplog.at_level(logging.DEBUG, logger="hermes_linear.router"):
        out = await route(ev, ctx)
    assert len(out) == 1 and isinstance(out[0], Ignore)
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warns) == 1
    msg = warns[0].getMessage()
    assert "'created'" in msg
    assert "creatorId" in msg and "content" in msg  # key names of both objects
    for value in (C_PROMPT, ev["agentSession"]["creatorId"], "Mike",
                  ev["agentActivity"]["content"]["body"], ev["agentActivity"]["id"]):
        assert value not in msg


# ------------------------------------- RET-311 §1.1: uploads on session messages (RET-350)

U_IMG = ('<linear-image>{"attrs": {"src": "https://uploads.linear.app/w/a/img.png?signature=s",'
         ' "title": "shot.png"}}</linear-image>')
U_EMBED = ('<linear-embed node-type="file">{"href": "https://uploads.linear.app/w/b/doc.pdf",'
           ' "name": "doc.pdf", "size": 10, "mimetype": "application/pdf",'
           ' "uploadState": "finished"}</linear-embed>')
U_MD = "[notes.txt](https://uploads.linear.app/w/c/notes.txt)"
UP_IMG = Upload(url="https://uploads.linear.app/w/a/img.png", name="shot.png")
UP_EMBED = Upload(url="https://uploads.linear.app/w/b/doc.pdf", name="doc.pdf", size=10,
                  mime="application/pdf")
UP_MD = Upload(url="https://uploads.linear.app/w/c/notes.txt", name="notes.txt")


def _ctx_with(issue_part: str, rest: str) -> str:
    return (f'<issue identifier="RET-62">\n<title>t</title>\n<description>{issue_part}'
            f"</description>\n</issue>\n\n{rest}")


def test_start_turn_uploads_is_last_defaulted_field():
    fields = dataclasses.fields(StartTurn)
    assert fields[-1].name == "uploads"
    turn = StartTurn("s", "a", "i", "c", None, "u", "n", "t", True, "ack")
    assert turn.uploads == ()


async def test_created_delegation_scans_request_not_issue(ctx):
    ev = copy.deepcopy(DELEGATION)
    ev["promptContext"] = _ctx_with(
        U_IMG, f"<guidance>{U_MD}</guidance>\n\n<user-request>\nsee {U_EMBED}\n</user-request>")
    (turn,) = _turns(await route(ev, ctx))
    assert turn.uploads == (UP_EMBED,)


async def test_created_mention_session_scans_request_not_issue(ctx):
    ev = copy.deepcopy(MENTION)
    ev["promptContext"] = _ctx_with(U_IMG, f"<user-request>\n{U_MD}\n</user-request>")
    (turn,) = _turns(await route(ev, ctx))
    assert turn.thread_id == M_SID  # a mention session, not a join
    assert turn.uploads == (UP_MD,)


async def test_prompted_scans_body(ctx):
    await route(copy.deepcopy(MENTION), ctx)
    ev = copy.deepcopy(PROMPTED)
    ev["agentActivity"]["content"]["body"] = f"two files: {U_MD} and {U_IMG}"
    (turn,) = _turns(await route(ev, ctx))
    assert turn.uploads == (UP_MD, UP_IMG)


async def test_mention_join_scans_thread_portion(ctx, store):
    store.set_mode(M_ISSUE, "delegated", 2)
    ev = copy.deepcopy(MENTION)
    ev["promptContext"] = _ctx_with(
        U_IMG, f'<primary-directive-thread comment-id="c"><comment>{U_MD}</comment>'
               "</primary-directive-thread>")
    (turn,) = _turns(await route(ev, ctx))
    assert turn.chat_id == f"{M_ISSUE}:2"
    assert turn.uploads == (UP_MD,)


async def test_chat_created_scans_body(ctx):
    ev = _chat_created()
    ev["promptContext"] = f"<guidance>{U_MD}</guidance>\nlook at {U_EMBED}"
    (turn,) = await route(ev, ctx)
    assert turn.uploads == (UP_EMBED,)


async def test_chat_prompted_scans_body(ctx):
    await route(_chat_created(), ctx)
    (turn,) = await route(_chat_prompted(f"and {U_IMG}"), ctx)
    assert turn.uploads == (UP_IMG,)


async def test_control_answer_has_no_uploads(ctx, store):
    await route(copy.deepcopy(MENTION), ctx)
    store.put_control("req-1", "clarify", M_SID, 1, ["a", "b"])
    ev = copy.deepcopy(PROMPTED)
    ev["agentActivity"]["content"]["body"] = f"a {U_MD}"
    out = await route(ev, ctx)
    assert [type(d) for d in out] == [ResolveControl]
    assert out[0].answer == f"a {U_MD}"


async def test_activity_metadata_logged(ctx, caplog):
    await route(copy.deepcopy(MENTION), ctx)
    ev = copy.deepcopy(PROMPTED)
    ev["agentActivity"]["sourceMetadata"] = {"type": "comment", "commentId": "c-77"}
    with caplog.at_level(logging.INFO, logger="hermes_linear.router"):
        await route(ev, ctx)
    recs = [r for r in caplog.records if "activity metadata" in r.getMessage()]
    assert len(recs) == 1 and recs[0].levelno == logging.INFO
    msg = recs[0].getMessage()
    assert f"session {M_SID} prompted" in msg
    assert 'sourceMetadata={"type": "comment", "commentId": "c-77"}' in msg
    assert "contextualMetadata=null" in msg

    caplog.clear()
    ev = copy.deepcopy(PROMPTED)  # sourceMetadata null, contextualMetadata absent
    ev["agentActivity"].pop("contextualMetadata", None)
    with caplog.at_level(logging.INFO, logger="hermes_linear.router"):
        await route(ev, ctx)
    assert not [r for r in caplog.records if "activity metadata" in r.getMessage()]


async def test_activity_metadata_log_is_capped(ctx, caplog):
    ev = _chat_created()
    ev["agentActivity"]["contextualMetadata"] = {"blob": "x" * (PAYLOAD_LOG_CAP * 2)}
    with caplog.at_level(logging.INFO, logger="hermes_linear.router"):
        await route(ev, ctx)
    (rec,) = [r for r in caplog.records if "activity metadata" in r.getMessage()]
    assert "contextualMetadata=" in rec.getMessage()
    assert len(rec.getMessage()) < PAYLOAD_LOG_CAP + 200


# ------------------------------------- RET-311 §3.2: guidance stored per session (RET-352)

G_TEAM = {"body": "Team rule", "origin": {"type": "Team", "team": {
    "id": "t-1", "key": "RET", "name": "Retail", "displayName": "Retail team",
    "parentId": None}}}
G_ORG = {"body": "Org rule", "origin": {"type": "Organization"}}
N_TEAM = {"body": "Team rule", "origin": "team", "team": "Retail team", "team_id": "t-1",
          "parent_id": None}
N_ORG = {"body": "Org rule", "origin": "workspace", "team": None, "team_id": None,
         "parent_id": None}
G_CTX = ('<issue identifier="RET-62">\n<title>t</title>\n</issue>\n\n'
         "<guidance>\n<rule>SECRET-GUIDANCE-RULE</rule>\n</guidance>\n\n"
         "<user-request>\nplease do it\n</user-request>")


def _with_guidance(ev: dict, rules) -> dict:
    ev["guidance"] = rules
    return ev


async def test_guidance_stored_on_created_and_prompted(ctx, store):
    await route(_with_guidance(copy.deepcopy(DELEGATION), [G_TEAM, G_ORG]), ctx)
    assert store.guidance(D_SID) == [N_TEAM, N_ORG]
    await route(_with_guidance(copy.deepcopy(MENTION), [G_ORG]), ctx)
    assert store.guidance(M_SID) == [N_ORG]
    await route(_with_guidance(copy.deepcopy(PROMPTED), [G_TEAM]), ctx)
    assert store.guidance(M_SID) == [N_TEAM]
    await route(_with_guidance(_chat_created(), [G_ORG]), ctx)
    assert store.guidance(C_SID) == [N_ORG]
    await route(_with_guidance(_chat_prompted(), [G_TEAM, G_ORG]), ctx)
    assert store.guidance(C_SID) == [N_TEAM, N_ORG]


async def test_guidance_absent_key_keeps_stored(ctx, store):
    await route(_with_guidance(copy.deepcopy(MENTION), [G_ORG]), ctx)
    ev = copy.deepcopy(PROMPTED)
    ev.pop("guidance", None)
    await route(ev, ctx)
    assert store.guidance(M_SID) == [N_ORG]
    ev = _chat_created()
    ev.pop("guidance", None)
    await route(ev, ctx)
    assert store.guidance(C_SID) is None  # never stored


async def test_guidance_null_clears(ctx, store):
    await route(_with_guidance(copy.deepcopy(MENTION), [G_ORG]), ctx)
    await route(_with_guidance(copy.deepcopy(PROMPTED), None), ctx)
    assert store.guidance(M_SID) == []
    await route(_with_guidance(copy.deepcopy(DELEGATION), []), ctx)
    assert store.guidance(D_SID) == []


async def test_guidance_stored_even_when_actor_refused(store):
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no)
    out = await route(_with_guidance(copy.deepcopy(MENTION), [G_TEAM]), ctx)
    assert out == [Refuse(M_SID, REFUSAL_TEXT)]
    assert store.guidance(M_SID) == [N_TEAM]
    out = await route(_with_guidance(_chat_created(), [G_ORG]), ctx)
    assert out == [Refuse(C_SID, REFUSAL_TEXT)]
    assert store.guidance(C_SID) == [N_ORG]


async def test_prompt_context_guidance_stripped(ctx, store):
    ev = copy.deepcopy(DELEGATION)
    ev["promptContext"] = G_CTX
    (turn,) = _turns(await route(ev, ctx))
    assert "<guidance" not in turn.text and "SECRET-GUIDANCE-RULE" not in turn.text
    assert "<user-request>\nplease do it\n</user-request>" in turn.text
    assert '<issue identifier="RET-62">' in turn.text  # the delegation keeps its issue


async def test_prompt_context_guidance_stripped_mention_session(ctx):
    ev = copy.deepcopy(MENTION)
    ev["promptContext"] = G_CTX
    (turn,) = _turns(await route(ev, ctx))
    assert turn.thread_id == M_SID  # a mention session, not a join
    assert "<guidance" not in turn.text and "SECRET-GUIDANCE-RULE" not in turn.text
    assert "<user-request>\nplease do it\n</user-request>" in turn.text


async def test_prompt_context_guidance_stripped_mention_join(ctx, store):
    store.set_mode(M_ISSUE, "delegated", 2)
    ev = copy.deepcopy(MENTION)
    ev["promptContext"] = "<guidance>SECRET-GUIDANCE-RULE</guidance>\nplain request"
    (turn,) = _turns(await route(ev, ctx))
    assert turn.chat_id == f"{M_ISSUE}:2"
    assert "SECRET-GUIDANCE-RULE" not in turn.text and "plain request" in turn.text


async def test_prompt_context_guidance_stripped_chat_created(ctx):
    ev = _chat_created()
    ev["promptContext"] = f"<guidance>SECRET-GUIDANCE-RULE</guidance>\n{C_PROMPT}"
    (turn,) = await route(ev, ctx)
    assert "<guidance" not in turn.text and "SECRET-GUIDANCE-RULE" not in turn.text
    assert C_PROMPT in turn.text
