"""linear_initiative (RET-311 spec §4.2; RET-354) through the real registry.

``FakeWorkspace`` (``ws``): RET-1 is the session issue SELF (project ``Hermes``,
``PROJECT``), OTH-9 (``OTHER``) is unrelated and without a project. Initiatives:
``Q1 bets`` (``INIT``) holds the Hermes project; ``Orion push`` (``INIT2``) holds none.
``ws.initiative_updates`` holds each initiative's updates oldest first.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from fake_workspace import PROJECT, FakeWorkspace
from test_agent_tools_generic import SELF, adapter, deny_mode, loop, pin_ctx  # noqa: F401

from hermes_linear import agent_tools, directory, tool_approval, tools_initiative, tools_read
from hermes_linear.agent_tools import TOOL_HANDLERS, TOOL_SCHEMAS
from hermes_linear.linear_client import LinearError
from hermes_linear.tool_approval import digest

OTHER = "uuid-other"
TOOL = "linear_initiative"
PID = PROJECT["id"]
INIT, INIT2 = "init-1", "init-2"


@pytest.fixture
def ws():
    w = FakeWorkspace()
    w.add_issue("RET-1", title="Session issue", uuid=SELF)
    w.add_issue("OTH-9", title="Unrelated", uuid=OTHER, project=None)
    w.add_initiative(INIT, "Q1 bets", projects=(PID,))
    w.add_initiative(INIT2, "Orion push", status="Planned")
    return w


def linear_initiative(args):
    return TOOL_HANDLERS[TOOL](args)


def _calls(ws, name):
    return [c[1] for c in ws.calls if c[0] == name]


def _requests(adapter) -> int:
    return adapter._store.conn.execute("SELECT COUNT(*) FROM approval_requests").fetchone()[0]


def _request(adapter, args):
    return adapter._store.request("sk", digest(TOOL, args))


def _approve_and_rerun(adapter, args):
    """The human's "Allow once": arm the stored request, then the identical re-call."""
    assert adapter._store.arm_request("sk", digest(TOOL, args)) is not None
    return linear_initiative(dict(args))


def _settings(adapter, **kw):
    adapter._settings = dataclasses.replace(adapter._settings, **kw)


def _seed_updates(ws, n, initiative=INIT, body=lambda i: f"update {i}"):
    ws.initiative_updates[initiative] = [
        {"id": f"iu-seed-{i}", "created_at": f"2026-11-{1 + i // 60:02d}T00:{i % 60:02d}:00Z",
         "author": "Neo", "health": "onTrack", "body": body(i),
         "url": f"https://e.test/iu-seed-{i}"} for i in range(n)]


# -- registration


def test_schema_and_registration():
    s = TOOL_SCHEMAS[TOOL]
    assert s["name"] == TOOL and "Linear app" in s["description"]
    for word in ("APPROVAL_REQUIRED", "INITIATIVE_NOT_FOUND", "MISSING_SCOPE"):
        assert word in s["description"], word
    props = s["parameters"]["properties"]
    assert list(props) == ["action", "initiative", "updates", "status", "body", "health"]
    assert props["action"]["enum"] == ["get", "list", "post_update"]
    assert props["health"]["enum"] == ["on_track", "at_risk", "off_track",
                                       "onTrack", "atRisk", "offTrack"]
    assert props["updates"]["type"] == "integer"
    assert all(props[k]["type"] == "string" for k in props if k != "updates")
    assert all(props[k].get("description") for k in props)
    assert s["parameters"]["required"] == ["action"]
    assert agent_tools.linear_initiative is TOOL_HANDLERS[TOOL]
    assert tools_initiative.HANDLERS == {TOOL: TOOL_HANDLERS[TOOL]}
    assert TOOL in agent_tools.__all__ and TOOL in tool_approval.GATED_TOOLS
    assert tool_approval.FIELD_TYPES[TOOL] == {
        "action": "string", "initiative": "string", "updates": "integer", "status": "string",
        "body": "string", "health": "string"}
    assert tools_initiative.INITIATIVE_BODY_MAX == 4_000
    assert tools_initiative.INITIATIVE_UPDATES_DEFAULT == 3
    assert tools_initiative.INITIATIVE_UPDATES_MAX == 20
    assert tools_initiative.INITIATIVE_LIST_MAX == 50
    assert list(TOOL_SCHEMAS)[-1] == TOOL
    assert directory.MISS_CODES["initiatives"] == "INITIATIVE_NOT_FOUND"


@pytest.mark.parametrize("args", [
    {"action": "nope"}, {"action": "get", "body": "b"}, {"action": "get", "status": "active"},
    {"action": "list", "initiative": "Q1 bets"}, {"action": "list", "updates": 3},
    {"action": "post_update", "body": "b", "updates": 2},
    {"action": "post_update", "body": "b", "status": "active"},
    {"action": "get", "initiative": "  "}, {"action": "get", "initiative": 5},
    {"action": "list", "status": "done"}, {"action": "list", "status": 1},
])
def test_bad_args(pin_ctx, ws, adapter, args):
    assert linear_initiative(args) == {"ok": False, "error": "BAD_ARGS"}
    assert ws.calls == [] and _requests(adapter) == 0


def test_foreign_null_args_count_as_absent(pin_ctx, ws):
    out = linear_initiative({"action": "list", "initiative": None, "body": None,
                             "health": None, "updates": None})
    assert out["ok"] is True, out


# -- get


def test_get_by_name_and_uuid(pin_ctx, ws, adapter):
    for ref in ("Orion push", "orion PUSH", " init-2 ", INIT2):
        out = linear_initiative({"action": "get", "initiative": ref})
        assert out["ok"] is True and out["initiative"]["id"] == INIT2, (ref, out)
    n = out["initiative"]
    assert (n["name"], n["status"], n["url"]) == (
        "Orion push", "Planned", f"https://linear.app/x/initiative/{INIT2}")
    assert _calls(ws, "initiatives") == [None]  # the directory fetched once
    miss = linear_initiative({"action": "get", "initiative": "Nope"})
    assert miss["ok"] is False and miss["error"] == "INITIATIVE_NOT_FOUND", miss
    assert miss["candidates"] == [{"id": INIT2, "name": "Orion push"},
                                  {"id": INIT, "name": "Q1 bets"}]
    assert ws.writes() == [] and _requests(adapter) == 0


def test_get_defaults_to_session_projects_single_initiative(pin_ctx, ws, adapter):
    ws.add_document("Brief", "b", initiative=INIT)
    out = linear_initiative({"action": "get"})
    assert out["ok"] is True, out
    n = out["initiative"]
    assert (n["id"], n["name"]) == (INIT, "Q1 bets")
    assert n["projects"] == [{"id": PID, "name": "Hermes", "status": "started"}]
    assert [d["title"] for d in n["documents"]] == ["Brief"]
    assert _calls(ws, "issue_get") == [SELF]
    assert _calls(ws, "project_initiatives") == [PID]
    assert _calls(ws, "initiative_detail") == [(INIT, 3)]
    assert ws.writes() == [] and _requests(adapter) == 0


def test_get_default_ambiguous_or_none_not_found(pin_ctx, ws, adapter):
    # several initiatives hold the session ticket's project: those are the candidates
    ws.add_initiative("init-3", "Also Hermes", projects=(PID,))
    out = linear_initiative({"action": "get"})
    assert out["ok"] is False and out["error"] == "INITIATIVE_NOT_FOUND", out
    assert out["candidates"] == [{"id": INIT, "name": "Q1 bets"},
                                 {"id": "init-3", "name": "Also Hermes"}]
    # the project is in no initiative: every initiative is a candidate
    ws.initiatives_rows[INIT]["projects"] = []
    ws.initiatives_rows["init-3"]["projects"] = []
    out = linear_initiative({"action": "get"})
    assert out["error"] == "INITIATIVE_NOT_FOUND"
    assert {c["id"] for c in out["candidates"]} == {INIT, INIT2, "init-3"}
    # a session ticket without a project
    pin_ctx(issue=OTHER)
    out = linear_initiative({"action": "get"})
    assert out["error"] == "INITIATIVE_NOT_FOUND" and len(out["candidates"]) == 3
    # a Linear call whose ticket was not found
    pin_ctx(issue=None)
    assert linear_initiative({"action": "get"})["error"] == "INITIATIVE_NOT_FOUND"
    assert _calls(ws, "initiative_detail") == [] and ws.writes() == []
    assert _requests(adapter) == 0


def test_get_outside_without_initiative_not_found(pin_ctx, ws, adapter):
    pin_ctx(linear=False)
    _settings(adapter, default_team="RET", default_project="Hermes",
              outside_session_writes="deny")  # reads work even when writes are denied
    out = linear_initiative({"action": "get"})
    assert out["ok"] is False and out["error"] == "INITIATIVE_NOT_FOUND", out
    assert len(out["candidates"]) == 2
    assert _calls(ws, "issue_get") == [] and _calls(ws, "project_initiatives") == []
    got = linear_initiative({"action": "get", "initiative": "Q1 bets"})
    assert got["ok"] is True and got["initiative"]["id"] == INIT
    # a Linear chat with no ticket: no tree, no default either
    pin_ctx(chat=True)
    assert linear_initiative({"action": "get"})["error"] == "INITIATIVE_NOT_FOUND"
    assert ws.writes() == [] and _requests(adapter) == 0


def test_get_updates_default_3_max_20(pin_ctx, ws):
    _seed_updates(ws, 25)
    assert len(linear_initiative({"action": "get"})["initiative"]["updates"]) == 3
    got = linear_initiative({"action": "get", "updates": 20})["initiative"]["updates"]
    assert [u["id"] for u in got] == [f"iu-seed-{i}" for i in range(24, 4, -1)]
    assert linear_initiative({"action": "get", "updates": 0})["initiative"]["updates"] == []
    assert linear_initiative({"action": "get", "updates": None})["ok"] is True
    assert _calls(ws, "initiative_detail") == [(INIT, 3), (INIT, 20), (INIT, 0), (INIT, 3)]
    before = len(ws.calls)
    for bad in (21, -1, True, "5", 2.5, [3]):
        assert linear_initiative({"action": "get", "updates": bad}) == {
            "ok": False, "error": "BAD_ARGS"}, bad
    assert len(ws.calls) == before


def test_get_cuts_bodies_4000(pin_ctx, ws):
    _seed_updates(ws, 3, body=lambda i: ["x" * 4_001, "y" * 4_000, "short"][i])
    ws.initiatives_rows[INIT]["description"] = "d" * 4_001
    n = linear_initiative({"action": "get"})["initiative"]
    assert [u["body"] for u in n["updates"]] == ["short", "y" * 4_000, "x" * 4_000]
    assert [u.get("body_truncated") for u in n["updates"]] == [None, None, True]
    assert n["description"] == "d" * 4_000 and n["description_truncated"] is True
    ws.initiatives_rows[INIT]["description"] = "short"
    assert "description_truncated" not in linear_initiative({"action": "get"})["initiative"]


def test_get_result_capped_like_issue_get(pin_ctx, ws):
    _seed_updates(ws, 20, body=lambda i: f"{i:02d}" + "z" * 3_998)
    out = linear_initiative({"action": "get", "updates": 20})
    n = out["initiative"]
    assert n["updates_truncated"] is True
    assert len(json.dumps(out, ensure_ascii=False)) <= tools_read.ISSUE_GET_MAX_CHARS
    ids = [u["id"] for u in n["updates"]]
    assert ids == [f"iu-seed-{i}" for i in range(19, 19 - len(ids), -1)] and 0 < len(ids) < 20


def test_get_never_asks(pin_ctx, ws, adapter):
    for args in ({"action": "get"}, {"action": "get", "initiative": "Orion push"},
                 {"action": "list"}, {"action": "list", "status": "planned"}):
        assert linear_initiative(dict(args))["ok"] is True
        assert _request(adapter, args) is None
    deny_mode(adapter)
    assert linear_initiative({"action": "get"})["ok"] is True
    pin_ctx(linear=False)
    _settings(adapter, outside_session_writes="approve")
    assert linear_initiative({"action": "get", "initiative": "Q1 bets"})["ok"] is True
    assert linear_initiative({"action": "list"})["ok"] is True
    assert _requests(adapter) == 0 and ws.writes() == []


# -- list


def test_list_all_and_status_filter(pin_ctx, ws):
    ws.add_initiative("init-3", "Archive", status="Completed")
    ws.initiatives_rows[INIT].update(health="atRisk", owner="Mike", target_date="2027-03-31")
    out = linear_initiative({"action": "list"})
    assert out == {"ok": True, "initiatives": [
        {"id": "init-3", "name": "Archive", "status": "Completed", "health": None,
         "owner": None, "target_date": None},
        {"id": INIT2, "name": "Orion push", "status": "Planned", "health": None,
         "owner": None, "target_date": None},
        {"id": INIT, "name": "Q1 bets", "status": "Active", "health": "atRisk",
         "owner": "Mike", "target_date": "2027-03-31"}]}
    for status in ("active", "Active", "ACTIVE"):
        got = linear_initiative({"action": "list", "status": status})["initiatives"]
        assert [n["id"] for n in got] == [INIT], status
    assert [n["id"] for n in linear_initiative(
        {"action": "list", "status": "completed"})["initiatives"]] == ["init-3"]
    assert ws.writes() == []


def test_list_caps_50(pin_ctx, ws):
    for i in range(60):
        ws.add_initiative(f"bulk-{i:02d}", f"Bulk {i:02d}")
    out = linear_initiative({"action": "list"})
    assert out["ok"] is True and out["truncated"] is True
    assert len(out["initiatives"]) == 50
    assert out["initiatives"][0]["name"] == "Bulk 00"
    assert "truncated" not in linear_initiative({"action": "list", "status": "planned"})


# -- post_update


def test_post_update_always_asks(pin_ctx, ws, adapter):
    """Q3: an initiative update always asks, the session ticket's own initiative included."""
    for args, iid, name in (
            ({"action": "post_update", "body": "Weekly: on track"}, INIT, "Q1 bets"),
            ({"action": "post_update", "body": "Orion news", "initiative": "Orion push"},
             INIT2, "Orion push")):
        n = len(_calls(ws, "initiative_update_create"))
        out = linear_initiative(dict(args))
        assert out["ok"] is False and out["error"] == "APPROVAL_REQUIRED", out
        assert name in out["message"] and TOOL in out["message"]
        assert len(_calls(ws, "initiative_update_create")) == n  # the first pass wrote nothing
        req = _request(adapter, args)
        assert req.targets == [iid] and req.tool == TOOL
        assert f'\n- initiative "{name}"\n' in req.message
        out = _approve_and_rerun(adapter, args)
        assert _calls(ws, "initiative_update_create")[-1] == (iid, args["body"], None)
        uid = ws.initiative_updates[iid][-1]["id"]
        assert out == {"ok": True, "update_id": uid,
                       "url": f"https://linear.app/x/initiative/{iid}/updates#{uid}"}
        assert _request(adapter, args) is None
    assert len(_calls(ws, "initiative_update_create")) == 2
    deny_mode(adapter)
    out = linear_initiative({"action": "post_update", "body": "again"})
    assert out == {"ok": False, "error": "OUT_OF_SCOPE"}
    assert len(ws.writes()) == 2


@pytest.mark.parametrize("given, sent", [
    ("on_track", "onTrack"), ("at_risk", "atRisk"), ("off_track", "offTrack"),
    ("onTrack", "onTrack"), ("atRisk", "atRisk"), ("offTrack", "offTrack"), (None, None)])
def test_post_update_health_map(pin_ctx, ws, adapter, given, sent):
    _settings(adapter, out_of_scope_writes="allow")
    out = linear_initiative({"action": "post_update", "body": "b", "health": given})
    assert out["ok"] is True, out
    assert _calls(ws, "initiative_update_create") == [(INIT, "b", sent)]


@pytest.mark.parametrize("health", ["great", "", "ON_TRACK", "on track", 1, True])
def test_post_update_bad_health(pin_ctx, ws, adapter, health):
    out = linear_initiative({"action": "post_update", "body": "b", "health": health})
    assert out == {"ok": False, "error": "BAD_ARGS"}
    assert ws.calls == [] and _requests(adapter) == 0


@pytest.mark.parametrize("extra", [{}, {"body": ""}, {"body": "  \n"}, {"body": None},
                                   {"body": 5}, {"health": "on_track"}])
def test_post_update_requires_body(pin_ctx, ws, adapter, extra):
    out = linear_initiative({"action": "post_update", **extra})
    assert out == {"ok": False, "error": "BAD_ARGS"}
    assert ws.calls == [] and _requests(adapter) == 0


def test_post_update_linear_call_without_ticket_refused(pin_ctx, ws, adapter):
    pin_ctx(issue=None)
    out = linear_initiative({"action": "post_update", "body": "b", "initiative": "Q1 bets"})
    assert out == {"ok": False, "error": "NOT_LINEAR_SESSION"}
    assert ws.writes() == [] and _requests(adapter) == 0


def test_post_update_no_initiative_not_found(pin_ctx, ws, adapter):
    pin_ctx(issue=OTHER)
    out = linear_initiative({"action": "post_update", "body": "b"})
    assert out["error"] == "INITIATIVE_NOT_FOUND" and out["candidates"]
    assert ws.writes() == [] and _requests(adapter) == 0


def test_post_update_outside_deny(pin_ctx, ws, adapter):
    pin_ctx(linear=False)
    _settings(adapter, outside_session_writes="deny")
    out = linear_initiative({"action": "post_update", "body": "from Slack",
                             "initiative": "Q1 bets"})
    assert out == {"ok": False, "error": "NOT_LINEAR_SESSION"}
    assert ws.calls == [] and _requests(adapter) == 0
    # approve: asks in the calling chat; the approved re-call posts once
    _settings(adapter, outside_session_writes="approve")
    args = {"action": "post_update", "body": "from Slack", "health": "at_risk",
            "initiative": "Q1 bets"}
    out = linear_initiative(dict(args))
    assert out["error"] == "APPROVAL_REQUIRED" and ws.writes() == []
    req = _request(adapter, args)
    assert req.targets == [INIT] and '\n- initiative "Q1 bets"\n' in req.message
    out = _approve_and_rerun(adapter, args)
    assert out["ok"] is True
    assert ws.writes() == [("initiative_update_create", (INIT, "from Slack", "atRisk"))]
    # outside without an initiative: nothing to default to
    out = linear_initiative({"action": "post_update", "body": "b"})
    assert out["error"] == "INITIATIVE_NOT_FOUND"


def test_post_update_linear_failure_keeps_code_and_message(pin_ctx, ws, adapter, monkeypatch):
    async def boom(*a, **k):
        raise LinearError("body too long", code="INVALID_INPUT")

    monkeypatch.setattr(ws, "initiative_update_create", boom)
    _settings(adapter, out_of_scope_writes="allow")
    out = linear_initiative({"action": "post_update", "body": "b"})
    assert out == {"ok": False, "error": "INVALID_INPUT", "message": "body too long"}


@pytest.mark.parametrize("method, args", [
    ("initiatives", {"action": "list"}),
    ("initiatives", {"action": "get", "initiative": "Q1 bets"}),
    ("project_initiatives", {"action": "get"}),
    ("initiative_detail", {"action": "get", "initiative": INIT}),
    ("initiative_update_create", {"action": "post_update", "body": "b"}),
])
def test_missing_scope_message(pin_ctx, ws, adapter, monkeypatch, method, args):
    async def forbidden(*a, **k):
        raise LinearError("Invalid scope: `initiative:read` or `initiative:write` required",
                          code="MISSING_SCOPE")

    monkeypatch.setattr(ws, method, forbidden)
    _settings(adapter, out_of_scope_writes="allow")
    out = linear_initiative(args)
    assert out == {"ok": False, "error": "MISSING_SCOPE",
                   "message": tools_initiative.MISSING_SCOPE_MESSAGE}
    assert "restart the gateway" in out["message"]
    assert tools_initiative.MISSING_SCOPE_MESSAGE == (
        "This install's Linear token predates the initiative scopes: restart the gateway so "
        "the plugin fetches a token with initiative:read/initiative:write.")
    assert ws.writes() == []
