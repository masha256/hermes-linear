"""RET-308 §5.3: every stop path, a dismissal included (R20), ends with exactly one final response.

A "final" response is a ``response`` activity without the ``continue`` signal (commentary,
RET-308 T6, is a continue response and never counts). Each test also asserts that nothing
is posted on the stopped session after that response.
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from test_adapter_inbound import (
    D_ISSUE, D_SID, DELEGATION, complete, deliver, prompted, undelegated_event,
)
from test_adapter_outbound import (  # noqa: F401  (fixtures)
    D_CHAT, env, session_env, settle,
)
from gateway.platforms.event import ProcessingOutcome

from hermes_linear import constants

META = {"thread_id": None}
B_SID = "sess-thread-b"


def stop_event(sid=D_SID, activity="act-stop"):
    return prompted(sid, D_ISSUE, "", activity, mention=sid != D_SID, signal="stop")


def dismissal_stop(activity="act-dismiss"):
    """What Linear sends when a running session is archived or its delegate removed (live
    test 2026-12-16): a ``prompted`` stop signal, body "stop", with dismissedAt set."""
    ev = prompted(D_SID, D_ISSUE, "stop", activity, signal="stop")
    ev["agentSession"]["dismissedAt"] = "2026-12-16T10:00:00.000Z"
    return ev


def session_acts(client, sid, start=0):
    """(type, body, signal) of every activity on ``sid`` from index ``start`` on."""
    return [(c["type"], c.get("body"), signal)
            for s, c, _eph, signal, *_ in client.activities[start:] if s == sid]


def finals(client, sid, start=0):
    return [body for kind, body, signal in session_acts(client, sid, start)
            if kind == "response" and signal != "continue"]


def assert_one_final(client, sid, body, start=0):
    acts = session_acts(client, sid, start)
    assert finals(client, sid, start) == [body], acts
    assert acts[-1][:2] == ("response", body), acts  # nothing after it


async def deliver_nowait(a, *events):
    for ev in events:
        a.deliver(copy.deepcopy(ev))
    await a._events.join()


# 1. handed off: /stop reaches the gateway, which completes the turn.
async def test_path1_handed_off_gateway_completes(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    first = gw.events[0]
    n = len(client.activities)
    await deliver(a, stop_event())
    stop_mid = gw.events[-1].message_id
    assert gw.events[-1].text == "/stop"
    await a.send(D_CHAT, "⚡ Stopped. You can continue this session.", reply_to=stop_mid,
                 metadata={"notify": True})
    await complete(a, first, ProcessingOutcome.CANCELLED)
    await settle(a, 0.05)
    assert_one_final(client, D_SID, "Stopped.", n)
    assert bodies_of(client, "error") == []


# 2. handed off, the gateway never completes: the STOP_SETTLE_S net answers.
async def test_path2_handed_off_never_completes(env, monkeypatch):
    a, client, gw, store, order = env
    monkeypatch.setattr(constants, "STOP_SETTLE_S", 0.05)
    await deliver(a, DELEGATION)
    first = gw.events[0]
    n = len(client.activities)
    await deliver(a, stop_event())
    stop_mid = gw.events[-1].message_id
    await settle(a, 0.1)
    assert finals(client, D_SID, n) == ["Stopped."]
    # The gateway completes late and acks: nothing more.
    await complete(a, first, ProcessingOutcome.CANCELLED)
    await a.send(D_CHAT, "⚡ Stopped.", reply_to=stop_mid, metadata={"notify": True})
    await settle(a, 0.05)
    assert_one_final(client, D_SID, "Stopped.", n)


# 3. still preparing (not handed off): cancelled here, nothing reached the gateway.
async def test_path3_preparing(env):
    a, client, gw, store, order = env
    client.snapshot_delay = 5.0  # the first-turn dispatch parks in the snapshot fetch
    await deliver_nowait(a, DELEGATION)
    await asyncio.sleep(0.05)
    assert gw.events == [] and a.turns.inflight
    n = len(client.activities)
    await deliver(a, stop_event())
    await settle(a, 0.05)
    assert gw.events == [] and a.turns.inflight == {}
    assert_one_final(client, D_SID, "Stopped.", n)


# 4. idle: nothing in flight or queued.
async def test_path4_idle(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await a.send(D_CHAT, "done", reply_to=gw.events[0].message_id, metadata={"notify": True})
    await complete(a, gw.events[0])
    n_events, n = len(gw.events), len(client.activities)
    await deliver(a, stop_event())
    await settle(a, 0.05)
    assert len(gw.events) == n_events  # no /stop to the gateway
    assert_one_final(client, D_SID, "Stopped.", n)


# 5. a question is pending: it is dropped first, then Stopped., and never re-posted.
async def test_path5_pending_question(env, session_env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    first = gw.events[0]
    session_env(platform="linear", message_id=first.message_id, chat_id=D_CHAT)
    await a.send_clarify(D_CHAT, "Which?", ["a", "b"], "clar-1", "sk", metadata=META)
    await a.retire_clarify_card("clar-1", "expired")
    await settle(a)
    assert store.control("clar-1").state == "pending"
    n = len(client.activities)
    await deliver(a, stop_event())
    assert store.control("clar-1") is None  # dropped before the stop is answered
    await complete(a, first, ProcessingOutcome.CANCELLED)
    await settle(a, 0.05)
    assert_one_final(client, D_SID, "Stopped.", n)
    assert not any(kind == "elicitation" for kind, *_ in session_acts(client, D_SID, n))


# 6. thread B stops while thread A runs in the shared ticket session.
async def test_path6_other_thread_in_shared_session(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    first = gw.events[0]
    await deliver(a, prompted(B_SID, D_ISSUE, "from thread b", "act-b", mention=True))
    assert a.turns.has_work(B_SID)  # queued behind A in the ticket session
    n_events, n = len(gw.events), len(client.activities)
    await deliver(a, stop_event(B_SID, "act-b-stop"))
    await settle(a, 0.05)
    assert len(gw.events) == n_events  # no /stop: A keeps running
    assert not a.turns.has_work(B_SID)
    assert a.turns.has_work(D_SID)
    assert_one_final(client, B_SID, "Stopped.", n)
    assert finals(client, D_SID, n) == []
    # A finishes normally; B gets nothing more and B's turn never runs.
    await a.send(D_CHAT, "A done", reply_to=first.message_id, metadata={"notify": True})
    await complete(a, first)
    await settle(a, 0.05)
    assert_one_final(client, D_SID, "A done", n)
    assert_one_final(client, B_SID, "Stopped.", n)
    assert [e.text for e in gw.events if e.text.endswith("from thread b")] == []


# 7. the stop races the turn's own final response: only the final is posted.
async def test_path7_stop_races_final(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    first = gw.events[0]
    n = len(client.activities)
    client.type_delay["thought"] = 0.1
    a.outbound._post(D_SID, {"type": "thought", "body": "slow"})  # the final queues behind
    task = asyncio.create_task(a.send(D_CHAT, "final", reply_to=first.message_id,
                                      metadata={"notify": True}))
    await asyncio.sleep(0.01)
    await deliver_nowait(a, stop_event())  # /stop goes to the gateway
    await asyncio.sleep(0)
    assert a.stop_message_ids and not task.done()
    task.cancel()  # /stop cancels the base task during the final send
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.create_task(a.on_processing_complete(first, ProcessingOutcome.CANCELLED))
    await settle(a, 0.2)
    assert_one_final(client, D_SID, "final", n)


# 8. a dismissal (archive, or the delegate removed): Linear sends a stop signal with
# dismissedAt set and holds the session in `stopping` until the agent posts. It is a Stop:
# exactly one "Stopped." and nothing after it, in every state (R20, live test 2026-12-16).
@pytest.mark.parametrize("state", ["handed_off", "never_completes", "preparing", "queued",
                                   "idle"])
async def test_path8_dismissal_stop_answers_once(env, monkeypatch, state):
    a, client, gw, store, order = env
    monkeypatch.setattr(constants, "STOP_SETTLE_S", 0.05)
    if state == "preparing":
        client.snapshot_delay = 5.0
        await deliver_nowait(a, DELEGATION)
        await asyncio.sleep(0.05)
        assert gw.events == [] and a.turns.inflight
    else:
        await deliver(a, DELEGATION)
        if state == "idle":
            await complete(a, gw.events[0])
        if state == "queued":
            await deliver(a, prompted(D_SID, D_ISSUE, "more", "act-2"))
    n = len(client.activities)
    await deliver(a, dismissal_stop())
    if state in ("handed_off", "queued"):
        assert gw.events[-1].text == "/stop"
        await a.send(D_CHAT, "⚡ Stopped.", reply_to=gw.events[-1].message_id,
                     metadata={"notify": True})
        await complete(a, gw.events[0], ProcessingOutcome.FAILURE)  # stop-induced
        await a.send(D_CHAT, "Sorry, I hit an error.")  # the base's anchorless error send
    await settle(a, 0.1)
    assert_one_final(client, D_SID, "Stopped.", n)
    assert bodies_of(client, "error") == []
    assert not a.turns.has_work(D_SID)
    if state == "queued":
        assert [e.text for e in gw.events if e.text.endswith("more")] == []


# 9. R21 (live test 2026-12-16): removing the delegate sends the Issue update (the plugin's
# un-delegation stop reaches the gateway ~0.5 s later) and then, ~0.9 s after it, Linear's own
# stop signal, which puts the session into `stopping`. Linear leaves `stopping` only on an
# activity posted AFTER that signal, so un-delegation stops QUIETLY and the stop signal gets
# the one "Stopped.".
async def gateway_answers(a, gw, first, outcome=ProcessingOutcome.CANCELLED):
    """The gateway acks every /stop and completes the stopped turn."""
    for stop in [e for e in gw.events if e.text == "/stop"]:
        await a.send(D_CHAT, "⚡ Stopped.", reply_to=stop.message_id, metadata={"notify": True})
    await complete(a, first, outcome)
    if outcome is ProcessingOutcome.FAILURE:
        await a.send(D_CHAT, "Sorry, I hit an error.")  # the base's anchorless error send
    await settle(a, 0.05)


# a. un-delegation of a busy turn; the gateway stop completes; THEN the stop signal.
async def test_r21_a_stop_signal_after_quiet_stop_completed_gets_the_reply(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    first = gw.events[0]
    n = len(client.activities)
    await deliver(a, undelegated_event())
    assert gw.events[-1].text == "/stop"
    await gateway_answers(a, gw, first)
    assert finals(client, D_SID, n) == []  # nothing before Linear's stop signal
    n_signal = len(client.activities)
    await deliver(a, dismissal_stop())
    await settle(a, 0.05)
    assert finals(client, D_SID, n) == ["Stopped."]
    assert_one_final(client, D_SID, "Stopped.", n_signal)  # posted after the signal
    assert bodies_of(client, "error") == []
    assert not a.turns.has_work(D_SID)


# b. un-delegation; the stop signal arrives BEFORE the gateway stop completes.
@pytest.mark.parametrize("outcome", [ProcessingOutcome.CANCELLED, ProcessingOutcome.FAILURE])
async def test_r21_b_stop_signal_before_quiet_stop_completes_answers_once(env, outcome):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    first = gw.events[0]
    n = len(client.activities)
    await deliver(a, undelegated_event())
    n_signal = len(client.activities)
    await deliver(a, dismissal_stop())
    assert finals(client, D_SID, n) == []  # the pending completion answers, not the signal
    await gateway_answers(a, gw, first, outcome)
    assert_one_final(client, D_SID, "Stopped.", n_signal)
    assert finals(client, D_SID, n) == ["Stopped."]
    assert bodies_of(client, "error") == []
    assert not a.turns.has_work(D_SID)


# c. the stop signal first, then un-delegation (before or after the gateway completes).
@pytest.mark.parametrize("undelegate_after_answer", [False, True])
async def test_r21_c_stop_signal_then_undelegation_answers_once(env, undelegate_after_answer):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    first = gw.events[0]
    n = len(client.activities)
    await deliver(a, dismissal_stop())
    assert gw.events[-1].text == "/stop"
    if undelegate_after_answer:
        await gateway_answers(a, gw, first)
        assert finals(client, D_SID, n) == ["Stopped."]
        await deliver(a, undelegated_event())
    else:
        await deliver(a, undelegated_event())
        await gateway_answers(a, gw, first)
    await settle(a, 0.05)
    assert_one_final(client, D_SID, "Stopped.", n)
    assert bodies_of(client, "error") == []
    assert not a.turns.has_work(D_SID)


# d. un-delegation of a busy turn, no stop signal ever: nothing at all, no fallback or error.
@pytest.mark.parametrize("state", ["cancelled", "failure", "never_completes", "preparing",
                                   "queued"])
async def test_r21_d_undelegation_without_stop_signal_posts_nothing(env, monkeypatch, state):
    a, client, gw, store, order = env
    monkeypatch.setattr(constants, "STOP_SETTLE_S", 0.05)
    if state == "preparing":
        client.snapshot_delay = 5.0
        await deliver_nowait(a, DELEGATION)
        await asyncio.sleep(0.05)
        assert gw.events == [] and a.turns.inflight
    else:
        await deliver(a, DELEGATION)
        first = gw.events[0]
        await a.send(D_CHAT, "commentary", metadata={  # a turn-end fallback candidate
            "thread_id": None, "reply_to_message_id": first.message_id, "_interim_send": True})
        if state == "queued":
            await deliver(a, prompted(D_SID, D_ISSUE, "more", "act-2"))
    n = len(client.activities)
    await deliver(a, undelegated_event())
    if state in ("cancelled", "queued"):
        await gateway_answers(a, gw, first)
    elif state == "failure":
        await gateway_answers(a, gw, first, ProcessingOutcome.FAILURE)
    elif state == "never_completes":
        await settle(a, 0.1)  # STOP_SETTLE_S net fires
        await complete(a, first, ProcessingOutcome.CANCELLED)  # late
    await settle(a, 0.1)
    assert finals(client, D_SID, n) == [], session_acts(client, D_SID, n)
    assert bodies_of(client, "error") == []
    assert not a.turns.has_work(D_SID)


# e. un-delegation of an idle session: nothing.
async def test_r21_e_undelegation_of_idle_session_posts_nothing(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    await a.send(D_CHAT, "done", reply_to=gw.events[0].message_id, metadata={"notify": True})
    await complete(a, gw.events[0])
    n_events, n = len(gw.events), len(client.activities)
    await deliver(a, undelegated_event())
    await settle(a, 0.05)
    assert len(gw.events) == n_events
    assert session_acts(client, D_SID, n) == []


# f. Stop on a genuinely idle session is path 4 (test_path4_idle): one "Stopped.".

# g. two stop signals in a row on a busy session: at most one "Stopped." per signal, never
# two for one signal. While the turn is still stopping, both are answered by the one gateway
# completion (one "Stopped." in total); after the answer, the second signal finds the
# session idle and gets its own "Stopped." (R21 removed R20's mark-dedupe).
@pytest.mark.parametrize("second_after_answer", [False, True])
async def test_r21_g_two_stop_signals(env, second_after_answer):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    first = gw.events[0]
    n = len(client.activities)
    await deliver(a, stop_event(activity="act-stop-1"))
    assert gw.events[-1].text == "/stop"
    if second_after_answer:
        await gateway_answers(a, gw, first)
        assert finals(client, D_SID, n) == ["Stopped."]
        n_second = len(client.activities)
        await deliver(a, stop_event(activity="act-stop-2"))
        await settle(a, 0.05)
        assert_one_final(client, D_SID, "Stopped.", n_second)
        assert finals(client, D_SID, n) == ["Stopped.", "Stopped."]
    else:
        await deliver(a, stop_event(activity="act-stop-2"))
        await gateway_answers(a, gw, first)
        assert_one_final(client, D_SID, "Stopped.", n)
    assert bodies_of(client, "error") == []
    assert not a.turns.has_work(D_SID)


# A new turn after the dismissal posts normally again.
async def test_new_turn_after_dismissal_posts_again(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    first = gw.events[0]
    await deliver(a, dismissal_stop())
    await complete(a, first, ProcessingOutcome.CANCELLED)
    await settle(a, 0.05)
    n = len(client.activities)
    await deliver(a, prompted(D_SID, D_ISSUE, "again", "act-again"))
    turn = gw.events[-1]
    assert turn.text.endswith("again")
    await a.send(D_CHAT, "commentary", metadata={
        "thread_id": None, "reply_to_message_id": turn.message_id, "_interim_send": True})
    await a.send(D_CHAT, "answer", reply_to=turn.message_id, metadata={"notify": True})
    await complete(a, turn)
    await settle(a, 0.05)
    acts = session_acts(client, D_SID, n)
    assert acts[0][0] == "thought"  # the new turn's ack
    assert ("response", "commentary", "continue") in acts
    assert_one_final(client, D_SID, "answer", n)


def bodies_of(client, kind):
    return [c.get("body") for _s, c, *_ in client.activities if c["type"] == kind]
