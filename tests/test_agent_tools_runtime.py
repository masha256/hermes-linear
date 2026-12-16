"""Agent tool runtime (RET-80): adapter resolution, loop bridge, write scope.

Thread tests run a real asyncio loop in a background thread, attach it as the adapter's
``event_loop`` and call the sync runtime from the test thread, as a tool worker would
(integration notes Q3).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time

import pytest

from test_adapter_inbound import (  # noqa: F401  (also registers the linear platform)
    D_ISSUE, DELEGATION, deliver, env, make_settings, prompted, D_SID)
from fake_linear import FakeLinear

from gateway.config import PlatformConfig
from gateway.platforms.event import ProcessingOutcome

from hermes_linear import adapter as adapter_mod
from hermes_linear import agent_tools
from hermes_linear.adapter import LinearAdapter
from hermes_linear.constants import TOOL_TIMEOUT_S
from hermes_linear.linear_client import LinearClient, LinearError
from hermes_linear.models import StartTurn
from hermes_linear.store import Store
from hermes_linear.turns import Turn


# ----------------------------------------------------------------- helpers


@pytest.fixture
def bg_loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="GATEWAY-LOOP", daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


@pytest.fixture
def session(monkeypatch):
    """Bind fake session vars for ``agent_tools.get_session_env``."""
    values: dict[str, str] = {}
    monkeypatch.setattr(agent_tools, "get_session_env",
                        lambda name, default="": values.get(name, default))

    def bind(**kw):
        values.clear()
        names = {"platform": "HERMES_SESSION_PLATFORM", "key": "HERMES_SESSION_KEY",
                 "message_id": "HERMES_SESSION_MESSAGE_ID", "chat_id": "HERMES_SESSION_CHAT_ID",
                 "thread_id": "HERMES_SESSION_THREAD_ID"}
        values.update({names[k]: v for k, v in kw.items()})
    return bind


@pytest.fixture
def registry(monkeypatch):
    adapters: dict[str, LinearAdapter] = {}
    monkeypatch.setattr(adapter_mod, "ADAPTERS", adapters)
    return adapters


def new_adapter(loop=None, client=None, store=None) -> LinearAdapter:
    a = LinearAdapter(PlatformConfig(enabled=True), settings=make_settings(), client=client,
                      store=store)
    a.event_loop = loop
    return a


def put_turn(a: LinearAdapter, session_key: str, chat_id: str, mid: str = "m1") -> None:
    d = StartTurn(agent_session_id="sid-" + mid, activity_id="act", issue_id=chat_id.split(":")[0],
                  chat_id=chat_id, thread_id=None, user_id="u", user_name="U", text="t",
                  first_turn=True, ack="")
    a.turns.inflight[(chat_id, None)] = Turn(decision=d, mid=mid, session_key=session_key)


def ctx_for(a, *, issue="ISSUE-SELF", key="sk", linear=True):
    return agent_tools.ToolContext(adapter=a, client=a._client if a else None,
                                   session_issue_id=issue if linear else None,
                                   session_key=key if linear else None, is_linear=linear)


# Issue tree on the fake API: self <- child <- grandchild; "unrelated" has no parent.
# "RET-9" is the identifier form of "grandchild".
TREE = {
    "ISSUE-SELF": {"id": "ISSUE-SELF", "parent": None},
    "child": {"id": "child", "parent": {"id": "ISSUE-SELF"}},
    "grandchild": {"id": "grandchild", "parent": {"id": "child"}},
    "RET-9": {"id": "grandchild", "parent": {"id": "child"}},
    "unrelated": {"id": "unrelated", "parent": None},
    "made": {"id": "made", "parent": None},
}
for _i in range(1, 8):  # deep chain: d1's parent is ISSUE-SELF, d7 is 7 levels below it
    TREE[f"d{_i}"] = {"id": f"d{_i}", "parent": {"id": "ISSUE-SELF" if _i == 1 else f"d{_i - 1}"}}


@pytest.fixture
async def linear():
    fake = FakeLinear()
    await fake.start()
    fake.on("IssueParent", lambda call: {"data": {"issue": TREE.get(call.variables["id"])}})
    client = LinearClient("cid", lambda: "secret", base_url=fake.url)
    yield fake, client
    await client.close()
    await fake.close()


# ----------------------------------------------------------------- write scope


async def test_writes_refused_outside_linear_session(session, registry, linear):
    _fake, client = linear
    a = new_adapter(client=client)
    registry["default"] = a
    session(platform="slack", key="agent:main:slack:dm:x")
    ctx = agent_tools.resolve_context()
    assert ctx.is_linear is False and ctx.adapter is a  # reads use the first adapter
    assert ctx.session_issue_id is None
    assert ctx.outside is True and ctx.session_key == "agent:main:slack:dm:x"  # RET-148
    assert await agent_tools.check_write_scope(ctx, "ISSUE-SELF") == "NOT_LINEAR_SESSION"


async def test_scope_allows_self_descendant_created(linear):
    _fake, client = linear
    store = Store.open(":memory:")
    store.record_created("ISSUE-SELF", "made")
    a = new_adapter(client=client, store=store)
    ctx = ctx_for(a)
    assert await agent_tools.check_write_scope(ctx, "ISSUE-SELF") is None
    assert await agent_tools.check_write_scope(ctx, "child") is None
    assert await agent_tools.check_write_scope(ctx, "grandchild") is None
    assert await agent_tools.check_write_scope(ctx, "RET-9") is None  # identifier form
    assert await agent_tools.check_write_scope(ctx, "made") is None
    # created issues belong to the session ticket, whatever the gateway session key
    assert await agent_tools.check_write_scope(ctx_for(a, key="other"), "made") is None
    assert await agent_tools.check_write_scope(ctx_for(a, issue="unrelated"), "made") \
        == "OUT_OF_SCOPE"
    a._store = None  # disconnected: only the tree scope is left
    assert await agent_tools.check_write_scope(ctx, "made") == "OUT_OF_SCOPE"
    assert await agent_tools.check_write_scope(ctx, "child") is None


async def test_scope_refuses_unrelated_issue(linear):
    _fake, client = linear
    ctx = ctx_for(new_adapter(client=client))
    assert await agent_tools.check_write_scope(ctx, "unrelated") == "OUT_OF_SCOPE"


async def test_scope_walk_is_bounded_to_five_levels(linear):
    fake, client = linear
    ctx = ctx_for(new_adapter(client=client))
    assert await agent_tools.check_write_scope(ctx, "d5") is None  # 5 levels below
    fake.calls.clear()
    assert await agent_tools.check_write_scope(ctx, "d7") == "OUT_OF_SCOPE"  # 7 levels below
    assert len(fake.gql_calls("IssueParent")) <= 5


async def test_scope_needs_a_session_issue(linear):
    _fake, client = linear
    ctx = ctx_for(new_adapter(client=client), issue=None)
    assert await agent_tools.check_write_scope(ctx, "ISSUE-SELF") == "NOT_LINEAR_SESSION"


# ----------------------------------------------------------------- run_on_adapter


def test_tool_times_out_cleanly(bg_loop):
    a = new_adapter(bg_loop)
    cancelled = threading.Event()

    async def slow():
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {"ok": True}

    start = time.monotonic()
    out = agent_tools.run_on_adapter(ctx_for(a), slow, timeout_s=0.1)
    assert out == {"ok": False, "error": "TIMEOUT"}
    assert time.monotonic() - start < 1
    assert cancelled.wait(1)  # the future was cancelled on the loop


def test_linear_error_maps_to_code(bg_loop):
    a = new_adapter(bg_loop)

    async def boom():
        raise LinearError("slow down", code="RATELIMITED")

    async def refused():
        raise LinearError("bad input", code="INVALID_INPUT",
                          detail="cycle belongs to another team")

    async def bare():
        raise LinearError("boom")

    async def other():
        raise KeyError("x")

    # spec §2.5: the Linear code (else LINEAR_ERROR) plus message (detail, else the text)
    assert agent_tools.run_on_adapter(ctx_for(a), boom) == {
        "ok": False, "error": "RATELIMITED", "message": "slow down"}
    assert agent_tools.run_on_adapter(ctx_for(a), refused) == {
        "ok": False, "error": "INVALID_INPUT", "message": "cycle belongs to another team"}
    assert agent_tools.run_on_adapter(ctx_for(a), bare) == {
        "ok": False, "error": "LINEAR_ERROR", "message": "boom"}
    assert agent_tools.run_on_adapter(ctx_for(a), other) == {"ok": False,
                                                             "error": "INTERNAL_ERROR"}


def test_unexpected_error_is_internal_and_logged(bg_loop, caplog):
    a = new_adapter(bg_loop)

    async def other():
        raise KeyError("secret-ish detail")

    with caplog.at_level("WARNING", logger="hermes_linear.agent_tools"):
        out = agent_tools.run_on_adapter(ctx_for(a), other)
    assert out == {"ok": False, "error": "INTERNAL_ERROR"}
    msgs = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("KeyError" in m for m in msgs)
    assert not any("secret-ish" in m for m in msgs)

    def bad_factory():
        raise ValueError("x")
    assert agent_tools.run_on_adapter(ctx_for(a), bad_factory) == {"ok": False,
                                                                   "error": "INTERNAL_ERROR"}


def test_result_passthrough_and_runs_on_loop(bg_loop):
    a = new_adapter(bg_loop)

    async def where():
        return {"ok": True, "thread": threading.current_thread().name}

    assert agent_tools.run_on_adapter(ctx_for(a), where) == {"ok": True, "thread": "GATEWAY-LOOP"}
    assert TOOL_TIMEOUT_S == 30.0


def test_wrong_thread_guard(bg_loop):
    a = new_adapter(bg_loop)
    called = []
    result: concurrent.futures.Future = concurrent.futures.Future()

    async def coro():
        called.append(1)
        return {"ok": True}

    def on_loop():
        start = time.monotonic()
        out = agent_tools.run_on_adapter(ctx_for(a), coro, timeout_s=5)
        result.set_result((out, time.monotonic() - start))

    bg_loop.call_soon_threadsafe(on_loop)
    out, took = result.result(2)
    assert out == {"ok": False, "error": "WRONG_THREAD"}
    assert took < 0.5 and called == []


def test_not_connected(registry, session):
    session(platform="linear", key="sk")
    ctx = agent_tools.resolve_context()  # no adapters
    assert ctx.adapter is None
    assert agent_tools.run_on_adapter(ctx, lambda: None) == {"ok": False, "error": "NOT_CONNECTED"}
    stopped = asyncio.new_event_loop()  # never run
    try:
        for loop in (None, stopped):
            out = agent_tools.run_on_adapter(ctx_for(new_adapter(loop)), lambda: None)
            assert out == {"ok": False, "error": "NOT_CONNECTED"}
    finally:
        stopped.close()
    out = agent_tools.run_on_adapter(ctx_for(new_adapter(stopped)), lambda: None)  # closed
    assert out == {"ok": False, "error": "NOT_CONNECTED"}


# ----------------------------------------------------------------- resolve_context


def test_issue_of_uses_router_chat_issue(monkeypatch):
    assert agent_tools._issue_of("ISSUE-2:1") == "ISSUE-2"
    assert agent_tools._issue_of("ISSUE-2") == "ISSUE-2"
    assert agent_tools._issue_of("chat:abc") is None  # RET-309: a chat has no issue
    assert agent_tools._issue_of(None) is None
    assert agent_tools._issue_of("") is None
    from hermes_linear import router
    monkeypatch.setattr(router, "chat_issue", lambda chat_id: f"via-router:{chat_id}")
    assert agent_tools._issue_of("X:1") == "via-router:X:1"  # one shared helper


def test_resolve_context_by_session_key(bg_loop, registry, session):
    first, second = new_adapter(bg_loop), new_adapter(bg_loop)
    registry["a"], registry["b"] = first, second
    put_turn(first, "agent:a:linear:dm:other:1", "other:1")
    put_turn(second, "agent:b:linear:dm:ISSUE-2:1", "ISSUE-2:1")
    session(platform="linear", key="agent:b:linear:dm:ISSUE-2:1", message_id="nope")
    ctx = agent_tools.resolve_context()
    assert ctx.adapter is second
    assert ctx.is_linear is True
    assert ctx.session_issue_id == "ISSUE-2"
    assert ctx.session_key == "agent:b:linear:dm:ISSUE-2:1"


def test_resolve_context_falls_back_to_message_id(bg_loop, registry, session, monkeypatch):
    from hermes_linear.outbound import Target
    first, second = new_adapter(bg_loop), new_adapter(bg_loop)
    registry["a"], registry["b"] = first, second
    seen = []

    def by_msg(env, *, by_message):
        seen.append(threading.current_thread().name)  # store is touched on the loop only
        if by_message and env.get("message_id") == "m9":
            return Target("sid", "m9", ("ISSUE-9:sid", None), "hook")
        return None

    monkeypatch.setattr(second.outbound, "tool_target", by_msg)
    session(platform="linear", key="agent:gone", message_id="m9")
    ctx = agent_tools.resolve_context()
    assert ctx.adapter is second and ctx.session_issue_id == "ISSUE-9"
    assert set(seen) == {"GATEWAY-LOOP"}


def test_resolve_context_unknown_linear_turn_has_no_ticket(bg_loop, registry, session):
    a = new_adapter(bg_loop)
    registry["a"] = a
    session(platform="linear", key="agent:gone")
    ctx = agent_tools.resolve_context()
    assert ctx.adapter is a and ctx.is_linear is True and ctx.session_issue_id is None
    assert ctx.outside is False  # RET-148: a Linear call without its ticket is not outside
    assert ctx.chat is False  # RET-309: no turn found is not a chat


def test_resolve_sets_chat(bg_loop, registry, session):
    """RET-309 Ruling R1: a found turn keyed ``chat:<sid>`` is a chat (no session issue,
    still Linear); the routing rule order is kept across adapters."""
    a = new_adapter(bg_loop)
    registry["a"] = a
    put_turn(a, "agent:a:linear:dm:chat:s1", "chat:s1")
    session(platform="linear", key="agent:a:linear:dm:chat:s1")
    ctx = agent_tools.resolve_context()
    assert ctx.adapter is a and ctx.chat is True and ctx.session_issue_id is None
    assert ctx.is_linear is True and ctx.outside is False
    assert ctx.session_key == "agent:a:linear:dm:chat:s1"
    # a ticket turn on another adapter, found by a later rule, never wins over it
    b = new_adapter(bg_loop)
    registry["b"] = b
    put_turn(b, "agent:b:linear:dm:ISSUE-2:1", "ISSUE-2:1", mid="m2")
    session(platform="linear", key="agent:a:linear:dm:chat:s1", message_id="m2")
    ctx = agent_tools.resolve_context()
    assert ctx.adapter is a and ctx.chat is True and ctx.session_issue_id is None
    # and a ticket turn found by key is not a chat
    session(platform="linear", key="agent:b:linear:dm:ISSUE-2:1")
    ctx = agent_tools.resolve_context()
    assert ctx.adapter is b and ctx.chat is False and ctx.session_issue_id == "ISSUE-2"


# ------------------------------------------------- created-issue scope lifecycle (RET-110)


async def test_created_scope_survives_turns_finishing_and_disconnect(env):
    a, client, gw, store, order = env
    await deliver(a, DELEGATION)
    store.record_created(D_ISSUE, "x")
    await asyncio.create_task(a.on_processing_complete(gw.events[0], ProcessingOutcome.SUCCESS))
    await a.wait_idle()
    assert store.created_by(D_ISSUE) == {"x"}  # no per-turn sweep any more
    assert not hasattr(a, "tool_created")


# ----------------------------------------------------------------- fix round 1


class RaisingClient:
    """``gql`` raises ``LinearError(code)`` on call ``fail_at`` (1-based), else walks TREE."""

    def __init__(self, code, fail_at=1):
        self.code, self.fail_at, self.n = code, fail_at, 0

    async def gql(self, query, variables):
        self.n += 1
        if self.n >= self.fail_at:
            raise LinearError("boom", code=self.code)
        return {"issue": TREE.get(variables["id"])}


async def test_scope_walk_linear_error_returns_code():
    a = new_adapter()
    for client, want in ((RaisingClient("NOT_FOUND"), "NOT_FOUND"),
                         (RaisingClient(None), "LINEAR_ERROR"),
                         (RaisingClient("RATELIMITED", fail_at=2), "RATELIMITED")):  # in the walk
        ctx = agent_tools.ToolContext(adapter=a, client=client, session_issue_id="ISSUE-SELF",
                                      session_key="sk", is_linear=True)
        assert await agent_tools.check_write_scope(ctx, "grandchild") == want


def test_cancelled_maps_to_not_connected(bg_loop):
    a = new_adapter(bg_loop)

    async def gets_cancelled():
        asyncio.current_task().cancel()  # as disconnect() cancelling the adapter's tasks
        await asyncio.sleep(1)

    assert agent_tools.run_on_adapter(ctx_for(a), gets_cancelled) == {
        "ok": False, "error": "NOT_CONNECTED"}


class _Boom:
    @property
    def event_loop(self):
        raise RuntimeError("broken adapter")


def test_resolve_context_never_raises(bg_loop, registry, session, monkeypatch):
    registry["x"] = _Boom()
    session(platform="linear", key="sk")
    ctx = agent_tools.resolve_context()
    assert ctx.adapter is None and ctx.session_issue_id is None
    assert agent_tools.run_on_adapter(ctx, lambda: None) == {"ok": False, "error": "NOT_CONNECTED"}

    def broken_env(name, default=""):
        raise LookupError(name)

    monkeypatch.setattr(agent_tools, "get_session_env", broken_env)
    ctx = agent_tools.resolve_context()
    assert ctx.adapter is None and ctx.is_linear is False


def test_resolve_context_checks_every_loop_before_blocking(bg_loop, registry, session):
    """On adapter B's loop, A's (wedged) loop is never waited on: WRONG_THREAD at once."""
    wedged = asyncio.new_event_loop()
    release = threading.Event()
    t = threading.Thread(target=wedged.run_forever, daemon=True)
    t.start()
    wedged.call_soon_threadsafe(release.wait, 5)  # A's loop is stuck
    first, second = new_adapter(wedged), new_adapter(bg_loop)
    registry["a"], registry["b"] = first, second
    session(platform="linear", key="sk")
    result: concurrent.futures.Future = concurrent.futures.Future()

    def on_loop():
        start = time.monotonic()
        c = agent_tools.resolve_context()
        result.set_result((c, agent_tools.run_on_adapter(c, lambda: None),
                           time.monotonic() - start))

    try:
        bg_loop.call_soon_threadsafe(on_loop)
        c, out, took = result.result(3)
        assert c.adapter is second and out == {"ok": False, "error": "WRONG_THREAD"}
        assert took < 1
    finally:
        release.set()
        wedged.call_soon_threadsafe(wedged.stop)
        t.join(5)
        wedged.close()


def test_fallback_prefers_session_profile(bg_loop, registry, session, monkeypatch):
    first, second = new_adapter(bg_loop), new_adapter(bg_loop)
    registry["a"], registry["b"] = first, second
    names = {"HERMES_SESSION_PLATFORM": "slack", "HERMES_SESSION_PROFILE": "b"}
    monkeypatch.setattr(agent_tools, "get_session_env", lambda n, d="": names.get(n, d))
    assert agent_tools.resolve_context().adapter is second  # non-Linear read
    names["HERMES_SESSION_PLATFORM"] = "linear"
    names["HERMES_SESSION_KEY"] = "agent:gone"
    c = agent_tools.resolve_context()  # Linear, no owning turn
    assert c.adapter is second and c.session_issue_id is None
    names["HERMES_SESSION_PROFILE"] = "nope"
    assert agent_tools.resolve_context().adapter is first  # unknown profile: the first


# ----------------------------------------------------------------- fix round 2


def test_fallback_default_profile_empty_env(bg_loop, registry, session, monkeypatch):
    """The default bot binds HERMES_SESSION_PROFILE='' but registers as 'default'."""
    first, default = new_adapter(bg_loop), new_adapter(bg_loop)
    registry["a"], registry["default"] = first, default
    names = {"HERMES_SESSION_PLATFORM": "slack", "HERMES_SESSION_PROFILE": ""}
    monkeypatch.setattr(agent_tools, "get_session_env", lambda n, d="": names.get(n, d))
    assert agent_tools.resolve_context().adapter is default
    del names["HERMES_SESSION_PROFILE"]
    assert agent_tools.resolve_context().adapter is default
    assert agent_tools._fallback(registry, None) is default
