"""``pre_llm_call`` injects the session's Linear guidance every turn (RET-311 spec §3.3).

Session vars are bound with Hermes's real ``gateway.session_context.set_session_vars`` (the
gateway binds them on the agent thread before ``_collect_pre_llm_call_context`` runs);
the adapter is a stand-in carrying only a real in-memory ``Store``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from gateway.session_context import clear_session_vars, set_session_vars

from hermes_linear import adapter as adapter_mod
from hermes_linear import guidance, hooks
from hermes_linear.store import Store

SID = "agent-session-1"
MID = "turn-mid-1"
CHAT = "issue-uuid:agent-session-1"
THREAD = "comment-1"
RULES = [
    {"body": "Be terse", "origin": "team", "team": "Retail", "team_id": "t-1",
     "parent_id": None},
    {"body": "Use UK spelling", "origin": "workspace", "team": None, "team_id": None,
     "parent_id": None},
]
# Hermes's real kwargs (agent/turn_context.py::_collect_pre_llm_call_context).
KW = dict(session_id="hermes-sess", task_id="t", turn_id="turn", user_message="hi",
          conversation_history=[], is_first_turn=True, model="m", platform="linear",
          parent_session_id="", sender_id="u")


@pytest.fixture
def store(monkeypatch):
    s = Store.open(":memory:")
    monkeypatch.setattr(adapter_mod, "ADAPTERS", {"neo": SimpleNamespace(_store=s)})
    yield s
    s.close()


@pytest.fixture
def bind():
    tokens = []

    def go(**env):
        tokens.append(set_session_vars(**env))

    yield go
    for t in reversed(tokens):
        clear_session_vars(t)


def _linear(bind, message_id=MID):
    bind(platform="linear", session_key="agent:main:linear:dm:x", message_id=message_id,
         chat_id=CHAT, thread_id=THREAD)


def test_hook_returns_block_for_linear_turn(store, bind):
    store.record_turn(MID, SID, CHAT, THREAD)
    store.set_guidance(SID, RULES)
    _linear(bind)
    assert hooks.on_pre_llm_call(**KW) == {"context": guidance.render(RULES)}


def test_hook_falls_back_to_latest_turn_for_chat(store, bind):
    store.record_turn("older-mid", "other-session", CHAT, THREAD)
    store.record_turn("newest-mid", SID, CHAT, THREAD)
    store.set_guidance(SID, RULES)
    _linear(bind, message_id="not-recorded")
    assert hooks.on_pre_llm_call(**KW) == {"context": guidance.render(RULES)}


def test_hook_message_id_wins_over_chat(store, bind):
    store.record_turn(MID, SID, CHAT, THREAD)
    store.record_turn("later-mid", "other-session", CHAT, THREAD)
    store.set_guidance(SID, RULES)
    store.set_guidance("other-session", [RULES[1]])
    _linear(bind)
    assert hooks.on_pre_llm_call(**KW) == {"context": guidance.render(RULES)}


def test_hook_none_off_linear(store, bind):
    store.record_turn(MID, SID, CHAT, THREAD)
    store.set_guidance(SID, RULES)
    assert hooks.on_pre_llm_call(**KW) is None  # nothing bound
    bind(platform="slack", message_id=MID, chat_id=CHAT, thread_id=THREAD)
    assert hooks.on_pre_llm_call(**{**KW, "platform": "slack"}) is None


def test_hook_none_without_turn_row(store, bind):
    store.set_guidance(SID, RULES)
    _linear(bind)
    assert hooks.on_pre_llm_call(**KW) is None


def test_hook_none_without_guidance(store, bind):
    store.record_turn(MID, SID, CHAT, THREAD)
    _linear(bind)
    assert hooks.on_pre_llm_call(**KW) is None  # never stored
    store.set_guidance(SID, [])
    assert hooks.on_pre_llm_call(**KW) is None


def test_hook_swallows_errors(store, bind, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("store closed")

    store.record_turn(MID, SID, CHAT, THREAD)
    store.set_guidance(SID, RULES)
    monkeypatch.setattr(store, "guidance", boom)
    _linear(bind)
    assert hooks.on_pre_llm_call(**KW) is None


def test_hook_no_adapters(monkeypatch, bind):
    monkeypatch.setattr(adapter_mod, "ADAPTERS", {})
    _linear(bind)
    assert hooks.on_pre_llm_call(**KW) is None


@pytest.mark.parametrize("message_id", [MID, "not-recorded"])
def test_hook_prefers_bound_profiles_adapter(monkeypatch, bind, message_id):
    """Final review: two adapters both hold a turn for this chat (and message id); the one of
    the bound ``HERMES_SESSION_PROFILE`` wins, wherever it sits in ``ADAPTERS``."""
    other, mine = Store.open(":memory:"), Store.open(":memory:")
    try:
        for s, sid in ((other, "other-session"), (mine, SID)):
            s.record_turn(MID, sid, CHAT, THREAD)
            s.set_guidance(sid, [RULES[1]] if s is other else RULES)
        monkeypatch.setattr(adapter_mod, "ADAPTERS", {"raymond": SimpleNamespace(_store=other),
                                                      "neo": SimpleNamespace(_store=mine)})
        bind(platform="linear", session_key="agent:main:linear:dm:x", message_id=message_id,
             chat_id=CHAT, thread_id=THREAD, profile="neo")
        assert hooks.on_pre_llm_call(**KW) == {"context": guidance.render(RULES)}
    finally:
        other.close()
        mine.close()
