"""Tests for hermes_linear.linear_client against tests/fake_linear."""

from __future__ import annotations

import asyncio
import base64

import aiohttp
import pytest

from hermes_linear.constants import TOKEN_RENEW_MARGIN_S, WRITE_RETRIES
from hermes_linear.linear_client import LinearClient, LinearError
from fake_linear import FakeLinear, Resp

APP_USER = "app-user-1"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
async def fake():
    f = FakeLinear()
    await f.start()
    f.on("Viewer", {"data": {"viewer": {"id": APP_USER, "name": "Hermes"}}})
    yield f
    await f.close()


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
async def client(fake, sleeps):
    async def fake_sleep(s):
        sleeps.append(s)

    c = LinearClient("cid", lambda: "s3cret", base_url=fake.url, sleep=fake_sleep)
    yield c
    await c.close()


# -- tokens ------------------------------------------------------------


async def test_token_client_credentials_basic_auth(fake, client):
    tok = await client.token()
    assert tok == "tok-1"
    (call,) = fake.token_calls()
    assert call.form == {
        "grant_type": "client_credentials",
        "scope": "read,write,app:mentionable,app:assignable,initiative:read,initiative:write",
    }
    expected = base64.b64encode(b"cid:s3cret").decode()
    assert call.headers["Authorization"] == f"Basic {expected}"
    assert call.headers["Content-Type"].startswith("application/x-www-form-urlencoded")


async def test_token_cached_until_margin(fake):
    clock = Clock()
    c = LinearClient("cid", lambda: "s", base_url=fake.url, clock=clock)
    try:
        assert await c.token() == "tok-1"
        clock.t += fake.expires_in - TOKEN_RENEW_MARGIN_S - 1
        assert await c.token() == "tok-1"
        assert len(fake.token_calls()) == 1
        clock.t += 1
        assert await c.token() == "tok-2"
        assert len(fake.token_calls()) == 2
    finally:
        await c.close()


async def test_client_secret_read_lazily(fake):
    secrets = iter(["first", "second"])
    clock = Clock()
    c = LinearClient("cid", lambda: next(secrets), base_url=fake.url, clock=clock)
    try:
        await c.token()
        clock.t += fake.expires_in
        await c.token()
        auths = [k.headers["Authorization"] for k in fake.token_calls()]
        assert auths == [
            "Basic " + base64.b64encode(b"cid:first").decode(),
            "Basic " + base64.b64encode(b"cid:second").decode(),
        ]
    finally:
        await c.close()


async def test_token_endpoint_error_raises(fake, client):
    fake.token_responses = [Resp(401, {"error": "invalid_client"})]
    with pytest.raises(LinearError) as ei:
        await client.token()
    assert ei.value.status == 401
    assert ei.value.code == "invalid_client"
    assert "s3cret" not in str(ei.value)


async def test_bearer_header_on_graphql(fake, client):
    await client.viewer_id()
    (call,) = fake.gql_calls("Viewer")
    assert call.headers["Authorization"] == "Bearer tok-1"


async def test_401_renews_once_and_retries(fake, client):
    await client.token()
    fake.reject_tokens = {"tok-1"}
    assert await client.viewer_id() == APP_USER
    assert len(fake.token_calls()) == 2
    assert [c.bearer for c in fake.gql_calls("Viewer")] == ["tok-1", "tok-2"]


async def test_401_twice_raises(fake, client):
    fake.reject_tokens = {"tok-1", "tok-2", "tok-3"}
    with pytest.raises(LinearError) as ei:
        await client.viewer_id()
    assert ei.value.status == 401
    assert len(fake.token_calls()) == 2
    assert len(fake.gql_calls("Viewer")) == 2


async def test_concurrent_401_single_renew(fake, client):
    await client.token()
    fake.reject_tokens = {"tok-1"}
    fake.on("User", lambda call: {"data": {"user": {
        "email": f"{call.variables['id']}@x", "name": call.variables["id"]}}})
    results = await asyncio.gather(*(client.user(f"u{i}") for i in range(10)))
    assert results == [(f"u{i}@x", f"u{i}") for i in range(10)]
    assert len(fake.token_calls()) == 2  # initial + exactly one renewal
    bearers = [c.bearer for c in fake.gql_calls("User")]
    assert bearers.count("tok-1") == 10
    assert bearers.count("tok-2") == 10


# -- rate limits / errors -----------------------------------------------


async def test_429_respects_retry_after(fake, client, sleeps):
    ok = {"data": {"viewer": {"id": APP_USER, "name": "Hermes"}}}
    fake.on("Viewer", Resp(429, None, {"Retry-After": "7"}),
            Resp(400, {"errors": [{"message": "slow down",
                                   "extensions": {"code": "RATELIMITED"}}]},
                 {"Retry-After": "2"}),
            ok)
    assert await client.viewer_id() == APP_USER
    assert sleeps == [7, 2]
    assert len(fake.gql_calls("Viewer")) == 3


async def test_retry_after_http_date_and_bounds(fake, client, sleeps):
    """Hermes's parse_retry_after_seconds reads the HTTP-date form too; the plugin still
    clamps to 60 s and falls back to 1 s when the header is absent or unreadable."""
    from email.utils import format_datetime
    from datetime import datetime, timedelta, timezone

    when = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=30), usegmt=True)
    ok = {"data": {"viewer": {"id": APP_USER, "name": "Hermes"}}}
    fake.on("Viewer", Resp(429, None, {"Retry-After": when}),
            Resp(429, None, {"Retry-After": "3600"}),
            Resp(429, None, {"Retry-After": "soon"}),
            ok)
    assert await client.viewer_id() == APP_USER
    assert 20 <= sleeps[0] <= 30
    assert sleeps[1:] == [60.0, 1.0]


async def test_requests_send_plugin_user_agent(fake, client):
    from hermes_linear.constants import PLUGIN_VERSION

    await client.viewer_id()
    (tok,) = fake.token_calls()
    (gql,) = fake.gql_calls("Viewer")
    for call in (tok, gql):
        ua = call.headers["User-Agent"]
        assert ua.startswith(f"hermes-linear/{PLUGIN_VERSION} Hermes-Agent/"), ua


async def test_429_gives_up_after_write_retries(fake, client, sleeps):
    fake.on("Viewer", Resp(429, None, {"Retry-After": "1"}))
    with pytest.raises(LinearError) as ei:
        await client.viewer_id()
    assert ei.value.code == "RATELIMITED"
    assert ei.value.status == 429
    assert len(sleeps) == WRITE_RETRIES
    assert len(fake.gql_calls("Viewer")) == WRITE_RETRIES + 1


async def test_graphql_errors_raise(fake, client):
    fake.on("Viewer", Resp(400, {"errors": [{"message": "Argument Validation Error",
                                             "extensions": {"code": "INVALID_INPUT"}}]}))
    with pytest.raises(LinearError) as ei:
        await client.viewer_id()
    assert ei.value.code == "INVALID_INPUT"
    assert ei.value.status == 400
    assert "Argument Validation Error" in str(ei.value)


async def test_graphql_errors_with_200_raise(fake, client):
    fake.on("Viewer", {"data": None, "errors": [{"message": "boom"}]})
    with pytest.raises(LinearError):
        await client.viewer_id()


async def test_server_error_non_json_raises(fake, client):
    fake.on("Viewer", Resp(502, None))
    with pytest.raises(LinearError) as ei:
        await client.viewer_id()
    assert ei.value.status == 502


# -- queries / mutations ------------------------------------------------


async def test_viewer_id_cached(fake, client):
    assert await client.viewer_id() == APP_USER
    assert await client.viewer_id() == APP_USER
    assert len(fake.gql_calls("Viewer")) == 1


async def test_user_returns_email_and_name(fake, client):
    fake.on("User", {"data": {"user": {"email": "a@b.c", "name": "Ann"}}})
    assert await client.user("u1") == ("a@b.c", "Ann")
    assert fake.gql_calls("User")[0].variables == {"id": "u1"}


async def test_create_activity_payload(fake, client):
    fake.on("AgentActivityCreate",
            {"data": {"agentActivityCreate": {"success": True, "agentActivity": {"id": "act-1"}}}})
    content = {"type": "elicitation", "body": "Pick one"}
    act = await client.create_activity(
        "sess-1", content, ephemeral=True, signal="select",
        signal_metadata={"options": [{"value": "a"}]},
    )
    assert act == "act-1"
    (call,) = fake.gql_calls("AgentActivityCreate")
    assert call.variables == {"input": {
        "agentSessionId": "sess-1",
        "content": content,
        "ephemeral": True,
        "signal": "select",
        "signalMetadata": {"options": [{"value": "a"}]},
    }}


async def test_create_activity_minimal_payload(fake, client):
    fake.on("AgentActivityCreate",
            {"data": {"agentActivityCreate": {"success": True, "agentActivity": {"id": "act-2"}}}})
    await client.create_activity("sess-1", {"type": "response", "body": "done"})
    (call,) = fake.gql_calls("AgentActivityCreate")
    assert call.variables == {"input": {
        "agentSessionId": "sess-1",
        "content": {"type": "response", "body": "done"},
        "ephemeral": False,
    }}


async def test_create_activity_unsuccessful_raises(fake, client):
    fake.on("AgentActivityCreate",
            {"data": {"agentActivityCreate": {"success": False, "agentActivity": None}}})
    with pytest.raises(LinearError):
        await client.create_activity("sess-1", {"type": "thought", "body": "x"})


async def test_create_session_on_issue_returns_id(fake, client):
    fake.on("AgentSessionCreateOnIssue", {"data": {"agentSessionCreateOnIssue": {
        "success": True, "agentSession": {"id": "sess-i"}}}})
    assert await client.create_session_on_issue("iss-1") == "sess-i"
    (call,) = fake.gql_calls("AgentSessionCreateOnIssue")
    assert call.variables == {"input": {"issueId": "iss-1"}}


def _session(sid, created, *, app=APP_USER, issue="iss-1", dismissed=None):
    return {"id": sid, "createdAt": created, "dismissedAt": dismissed, "status": "active",
            "appUser": {"id": app}, "issue": {"id": issue, "identifier": "ENG-1"}}


async def test_app_sessions_filtered_to_viewer(fake, client):
    fake.on("AppSessions", {"data": {"agentSessions": {"nodes": [
        _session("old", "2026-11-01T00:00:00.000Z"),
        _session("other-app", "2026-11-05T00:00:00.000Z", app="someone-else"),
        _session("dismissed", "2026-11-06T00:00:00.000Z", dismissed="2026-11-07T00:00:00.000Z"),
        _session("other-issue", "2026-11-08T00:00:00.000Z", issue="iss-2"),
        _session("new", "2026-11-10T00:00:00.000Z"),
    ]}}})
    sessions = await client.app_sessions_on_issue("iss-1")
    assert [s["id"] for s in sessions] == ["new", "old"]


async def test_update_session_plan_and_urls(fake, client):
    fake.on("AgentSessionUpdate", {"data": {"agentSessionUpdate": {"success": True}}})
    plan = [{"content": "Investigate", "status": "inProgress"}]
    urls = [{"label": "PR", "url": "https://example.com/pr/1"}]
    await client.update_session("sess-1", plan=plan, external_urls=urls)
    (call,) = fake.gql_calls("AgentSessionUpdate")
    assert call.variables == {"id": "sess-1", "input": {"plan": plan, "externalUrls": urls}}


async def test_update_session_added_urls(fake, client):
    fake.on("AgentSessionUpdate", {"data": {"agentSessionUpdate": {"success": True}}})
    urls = [{"label": "Hermes session", "url": "https://h/s/1"}]
    await client.update_session("sess-1", added_external_urls=urls)
    (call,) = fake.gql_calls("AgentSessionUpdate")
    assert call.variables == {"id": "sess-1", "input": {"addedExternalUrls": urls}}
    with pytest.raises(ValueError):
        await client.update_session("sess-1", external_urls=urls, added_external_urls=urls)


async def test_update_session_summary(fake, client):
    fake.on("AgentSessionUpdate", {"data": {"agentSessionUpdate": {"success": True}}})
    await client.update_session("sess-1", summary="t")
    (call,) = fake.gql_calls("AgentSessionUpdate")
    assert call.variables == {"id": "sess-1", "input": {"summary": "t"}}


async def test_presentation_snapshot_shape(fake, client):
    fake.on("PresentationSnapshot", {"data": {"issue": {
        "documents": {"nodes": [
            {"title": "Spec: Design", "creator": {"id": APP_USER}},
            {"title": "Notes", "creator": None},
        ]},
        "children": {"nodes": [
            {"title": "T1 · a", "state": {"type": "started"},
             "labels": {"nodes": [{"name": "Blocked"}, {"name": "bug"}]}},
            {"title": "T2 · b", "state": None, "labels": None},
        ]},
        "attachments": {"nodes": [{"url": "https://github.com/a/b/pull/1"}, {"url": None}]},
    }}})
    snap = await client.presentation_snapshot("iss-1")
    assert snap == {
        "documents": [{"title": "Spec: Design", "creator_id": APP_USER},
                      {"title": "Notes", "creator_id": None}],
        "children": [{"title": "T1 · a", "state_type": "started", "labels": ["Blocked", "bug"]},
                     {"title": "T2 · b", "state_type": None, "labels": []}],
        "attachments": ["https://github.com/a/b/pull/1"],
    }
    (call,) = fake.gql_calls("PresentationSnapshot")
    assert call.variables == {"id": "iss-1"}
    q = " ".join(call.json["query"].split())
    assert "children(first: 250)" in q
    for part in ("documents", "creator { id }", "state { type }", "labels { nodes { name } }",
                 "attachments { nodes { url } }"):
        assert part in q


async def test_presentation_snapshot_missing_issue_raises(fake, client):
    fake.on("PresentationSnapshot", {"data": {"issue": None}})
    with pytest.raises(LinearError):
        await client.presentation_snapshot("iss-gone")


async def test_update_session_noop_without_fields(fake, client):
    await client.update_session("sess-1")
    assert fake.gql_calls("AgentSessionUpdate") == []


async def test_issue_snapshot_shape(fake, client):
    fake.on("IssueSnapshot", {"data": {"issue": {
        "identifier": "ENG-1", "title": "Fix it", "description": "Body",
        "state": {"name": "Todo", "type": "unstarted"},
        "labels": {"nodes": [{"id": "l1", "name": "bug"}, {"id": "l2", "name": "p1"}]},
        "assignee": {"name": "Ann"},
        "project": {"id": "p1", "name": "Proj"},
        "team": {"id": "t1"},
    }}})
    snap = await client.issue_snapshot("iss-1")
    assert snap == {
        "identifier": "ENG-1", "title": "Fix it", "description": "Body",
        "state": {"name": "Todo", "type": "unstarted"},
        "labels": ["bug", "p1"],
        "assignee": "Ann",
        "project": {"id": "p1", "name": "Proj"},
        "team": {"id": "t1"},
    }
    assert fake.gql_calls("IssueSnapshot")[0].variables == {"id": "iss-1"}


async def test_issue_snapshot_nulls(fake, client):
    fake.on("IssueSnapshot", {"data": {"issue": {
        "identifier": "ENG-2", "title": "T", "description": None,
        "state": {"name": "Backlog", "type": "backlog"},
        "labels": {"nodes": []}, "assignee": None, "project": None, "team": {"id": "t1"},
    }}})
    snap = await client.issue_snapshot("iss-2")
    assert snap["assignee"] is None and snap["project"] is None
    assert snap["labels"] == [] and snap["description"] == ""


async def test_move_to_first_started_picks_lowest_position(fake, client):
    fake.on("TeamStartedStates", {"data": {"team": {"states": {"nodes": [
        {"id": "s-review", "name": "In Review", "position": 3.0},
        {"id": "s-prog", "name": "In Progress", "position": 1.5},
        {"id": "s-qa", "name": "QA", "position": 2.0},
    ]}}}})
    fake.on("IssueUpdate", {"data": {"issueUpdate": {"success": True}}})
    assert await client.move_to_first_started("iss-1", "t1") is True
    assert fake.gql_calls("TeamStartedStates")[0].variables == {"teamId": "t1"}
    (upd,) = fake.gql_calls("IssueUpdate")
    assert upd.variables == {"id": "iss-1", "input": {"stateId": "s-prog"}}


async def test_move_to_first_started_none(fake, client):
    fake.on("TeamStartedStates", {"data": {"team": {"states": {"nodes": []}}}})
    assert await client.move_to_first_started("iss-1", "t1") is False
    assert fake.gql_calls("IssueUpdate") == []


# -- session lifecycle -------------------------------------------------


async def test_close_leaves_injected_session_open(fake):
    async with aiohttp.ClientSession() as s:
        c = LinearClient("cid", lambda: "s", base_url=fake.url, session=s)
        await c.token()
        await c.close()
        assert not s.closed


async def test_close_closes_own_session(fake):
    c = LinearClient("cid", lambda: "s", base_url=fake.url)
    await c.token()
    own = c._session
    await c.close()
    assert own.closed


async def test_viewer_returns_handle_and_caches_id(fake, client):
    fake.on("Viewer", {"data": {"viewer": {"id": APP_USER, "name": "Hermes",
                                           "displayName": "hermes"}}})
    v = await client.viewer()
    assert v == {"id": APP_USER, "name": "Hermes", "displayName": "hermes"}
    assert "displayName" in fake.gql_calls("Viewer")[0].json["query"]
    assert await client.viewer_id() == APP_USER
    assert len(fake.gql_calls("Viewer")) == 1


# -- agent tool operations (RET-76) --------------------------------------

ISSUE_NODE = {
    "id": "uuid-1", "identifier": "RET-1", "title": "T", "description": "D",
    "url": "https://linear.app/x/issue/RET-1",
    "state": {"id": "s1", "name": "Todo", "type": "unstarted"},
    "team": {"id": "t1"},
    "project": {"id": "p1", "name": "P",
                "externalLinks": {"nodes": [{"label": "Spec", "url": "https://e.test/s"}]}},
    "parent": {"id": "uuid-0", "identifier": "RET-0"},
    "labels": {"nodes": [{"id": "l1", "name": "Bug"}]},
    "children": {"nodes": [{"id": "uuid-2", "identifier": "RET-2", "title": "C",
                            "subIssueSortOrder": 1.5, "state": {"type": "started"}}]},
}


async def test_client_issue_get_shape(fake, client):
    fake.on("IssueGet", {"data": {"issue": ISSUE_NODE}})
    i = await client.issue_get("RET-1")
    (call,) = fake.gql_calls("IssueGet")
    assert call.variables == {"id": "RET-1"}
    for field in ("subIssueSortOrder", "externalLinks", "children", "parent", "url",
                  "creator { id }"):
        assert field in call.json["query"]
    assert i["id"] == "uuid-1" and i["state"]["type"] == "unstarted"
    assert i["labels"] == [{"id": "l1", "name": "Bug"}]
    assert i["children"] == ISSUE_NODE["children"]["nodes"]
    assert i["project"]["externalLinks"] == [{"label": "Spec", "url": "https://e.test/s"}]
    assert i["parent"] == {"id": "uuid-0", "identifier": "RET-0"}


DETAILS_NODE = {
    "assignee": {"id": "u1", "name": "Mike"}, "delegate": None, "priority": 2,
    "priorityLabel": "High", "estimate": 3, "dueDate": "2026-12-01",
    "cycle": {"id": "c4", "number": 4, "name": "C4"}, "projectMilestone": None,
    "relations": {"nodes": []}, "inverseRelations": {"nodes": []},
    "attachments": {"nodes": [{"id": "a1", "title": "PR", "subtitle": None,
                               "url": "https://e.test/a", "sourceType": "github"}]},
}


async def test_issue_details_query(fake, client):
    fake.on("IssueDetails", {"data": {"issue": DETAILS_NODE}})
    assert await client.issue_details("uuid-1") == DETAILS_NODE
    (call,) = fake.gql_calls("IssueDetails")
    assert call.variables == {"id": "uuid-1"}
    q = call.json["query"]
    for field in ("delegate { id name }", "priorityLabel", "projectMilestone { id name }",
                  "relations(first: 50)", "inverseRelations(first: 50)",
                  "attachments(first: 50)", "sourceType"):
        assert field in q


async def test_issue_details_null_is_not_found(fake, client):
    fake.on("IssueDetails", {"data": {"issue": None}})
    with pytest.raises(LinearError) as ei:
        await client.issue_details("uuid-404")
    assert ei.value.code == "NOT_FOUND"


async def test_issue_threads_query(fake, client):
    threads = [{"id": "c1", "url": "u", "body": "b", "createdAt": "2026-11-01T00:00:00Z",
                "resolvedAt": None, "user": {"id": "u1", "name": "Mike"},
                "children": {"nodes": [{"id": "c2", "body": "r", "createdAt": "x",
                                        "resolvedAt": None, "user": None}]}}]
    fake.on("IssueThreads", {"data": {"issue": {"comments": {"nodes": threads}}}})
    assert await client.issue_threads("uuid-1", 7) == threads
    (call,) = fake.gql_calls("IssueThreads")
    assert call.variables == {"id": "uuid-1", "first": 7}
    q = " ".join(call.json["query"].split())
    assert ("comments(first: $first, orderBy: createdAt, filter: { parent: { null: true } })"
            in q)
    assert "children(first: 50, orderBy: createdAt)" in q


async def test_issue_threads_null_issue_is_not_found(fake, client):
    fake.on("IssueThreads", {"data": {"issue": None}})
    with pytest.raises(LinearError) as ei:
        await client.issue_threads("uuid-404", 1)
    assert ei.value.code == "NOT_FOUND"


SEARCH_FIELDS = ("identifier", "title", "url", "updatedAt", "priority", "state { name }",
                 "assignee { name }", "delegate { name }", "project { name }",
                 "pageInfo { hasNextPage endCursor }")
SEARCH_CONN = {"nodes": [{"identifier": "RET-1", "title": "T", "url": "u", "updatedAt": "t",
                          "priority": 0, "state": {"name": "Todo"}, "assignee": None,
                          "delegate": None, "project": None}],
               "pageInfo": {"hasNextPage": True, "endCursor": "e1"}}


async def test_search_issues_query(fake, client):
    fake.on("SearchIssues", {"data": {"searchIssues": SEARCH_CONN}})
    flt = {"team": {"key": {"eq": "RET"}}}
    assert await client.search_issues("attach", flt, True, 7, "c1") == SEARCH_CONN
    (call,) = fake.gql_calls("SearchIssues")
    assert call.variables == {"term": "attach", "filter": flt, "includeComments": True,
                              "first": 7, "after": "c1"}
    q = " ".join(call.json["query"].split())
    assert ("searchIssues(term: $term, filter: $filter, includeComments: $includeComments, "
            "first: $first, after: $after)") in q
    for field in SEARCH_FIELDS:
        assert field in q, field


async def test_list_issues_query(fake, client):
    fake.on("ListIssues", {"data": {"issues": SEARCH_CONN}})
    assert await client.list_issues({}, 25, None) == SEARCH_CONN
    (call,) = fake.gql_calls("ListIssues")
    assert call.variables == {"filter": {}, "first": 25, "after": None}
    q = " ".join(call.json["query"].split())
    assert "issues(filter: $filter, first: $first, after: $after, orderBy: updatedAt)" in q
    for field in SEARCH_FIELDS:
        assert field in q, field


@pytest.mark.parametrize("op, key", [("SearchIssues", "searchIssues"), ("ListIssues", "issues")])
async def test_search_and_list_missing_connection_is_linear_error(fake, client, op, key):
    fake.on(op, {"data": {key: None}})
    with pytest.raises(LinearError):
        if op == "SearchIssues":
            await client.search_issues("x", {}, False, 1, None)
        else:
            await client.list_issues({}, 1, None)


async def test_client_issue_get_null_is_not_found(fake, client):
    fake.on("IssueGet", {"data": {"issue": None}})
    with pytest.raises(LinearError) as ei:
        await client.issue_get("RET-404")
    assert ei.value.code == "NOT_FOUND"


async def test_client_issue_create(fake, client):
    created = {"id": "uuid-9", "identifier": "RET-9", "title": "N", "url": "u"}
    fake.on("IssueCreate", {"data": {"issueCreate": {"success": True, "issue": created}}})
    inp = {"teamId": "t1", "title": "N", "parentId": "uuid-1"}
    assert await client.issue_create(inp) == created
    assert fake.gql_calls("IssueCreate")[0].variables == {"input": inp}


async def test_client_issue_create_unsuccessful(fake, client):
    fake.on("IssueCreate", {"data": {"issueCreate": {"success": False, "issue": None}}})
    with pytest.raises(LinearError):
        await client.issue_create({"teamId": "t1", "title": "N"})


async def test_client_issue_update(fake, client):
    out = {"id": "uuid-1", "identifier": "RET-1", "title": "T", "url": "u"}
    fake.on("IssueUpdate", {"data": {"issueUpdate": {"success": True, "issue": out}}})
    assert await client.issue_update("uuid-1", {"addedLabelIds": ["l1"]}) == out
    assert fake.gql_calls("IssueUpdate")[0].variables == {"id": "uuid-1",
                                                          "input": {"addedLabelIds": ["l1"]}}


async def test_client_issue_update_parent_passes_through(fake, client):
    """Reparent and detach (RET-110): ``parentId`` reaches Linear as given, null included."""
    out = {"id": "uuid-1", "identifier": "RET-1", "title": "T", "url": "u"}
    fake.on("IssueUpdate", {"data": {"issueUpdate": {"success": True, "issue": out}}})
    await client.issue_update("uuid-1", {"parentId": "uuid-p"})
    await client.issue_update("uuid-1", {"parentId": None})
    sent = [c.variables["input"] for c in fake.gql_calls("IssueUpdate")]
    assert sent == [{"parentId": "uuid-p"}, {"parentId": None}]


async def test_client_comment_create_and_update(fake, client):
    fake.on("CommentCreate", {"data": {"commentCreate": {"success": True, "comment": {"id": "c1"}}}})
    fake.on("CommentUpdate", {"data": {"commentUpdate": {"success": True, "comment": {"id": "c1"}}}})
    assert await client.comment_create("uuid-1", "hi") == "c1"
    assert fake.gql_calls("CommentCreate")[0].variables == {
        "input": {"issueId": "uuid-1", "body": "hi"}}
    assert await client.comment_update("c1", "edited") is None
    assert fake.gql_calls("CommentUpdate")[0].variables == {"id": "c1",
                                                            "input": {"body": "edited"}}


async def test_client_comment_create_with_parent(fake, client):
    """A thread reply (RET-121 §1.5): ``parentId`` is sent only when given."""
    fake.on("CommentCreate", {"data": {"commentCreate": {"success": True, "comment": {"id": "c2"}}}})
    assert await client.comment_create("uuid-1", "re", parent_id="c1") == "c2"
    assert fake.gql_calls("CommentCreate")[0].variables == {
        "input": {"issueId": "uuid-1", "body": "re", "parentId": "c1"}}


async def test_client_comment_get(fake, client):
    fake.on("CommentGet", {"data": {"comment": {
        "id": "c2", "resolvedAt": None, "issue": {"id": "uuid-1"}, "parent": {"id": "c1"}}}},
            {"data": {"comment": {"id": "c1", "resolvedAt": "2026-11-24T15:25:05.210Z",
                                  "issue": {"id": "uuid-1"}, "parent": None}}})
    assert await client.comment_get("c2") == {"id": "c2", "issue_id": "uuid-1",
                                              "parent_id": "c1", "resolved_at": None,
                                              "document_content_id": None}
    assert await client.comment_get("c1") == {"id": "c1", "issue_id": "uuid-1",
                                              "parent_id": None,
                                              "resolved_at": "2026-11-24T15:25:05.210Z",
                                              "document_content_id": None}
    assert fake.gql_calls("CommentGet")[0].variables == {"id": "c2"}


async def test_client_comment_get_document_content(fake, client):
    """A document comment (RET-310 §5): no issue, its document content id."""
    fake.on("CommentGet", {"data": {"comment": {
        "id": "123f37b1", "resolvedAt": None, "issue": None, "parent": {"id": "af26788f"},
        "documentContent": {"id": "e99e5230"}}}})
    assert await client.comment_get("123f37b1") == {
        "id": "123f37b1", "issue_id": None, "parent_id": "af26788f", "resolved_at": None,
        "document_content_id": "e99e5230"}
    assert "documentContent { id }" in " ".join(
        fake.gql_calls("CommentGet")[0].json["query"].split())


# Real Linear's answer for an unknown comment id, UUID or not (live probe RET-142).
COMMENT_NOT_FOUND_BODY = {"data": None, "errors": [{
    "message": "Entity not found: Comment", "path": ["comment"],
    "extensions": {"code": "INPUT_ERROR", "type": "invalid input", "userError": True,
                   "userPresentableMessage": "Could not find referenced Comment."}}]}


async def test_client_comment_get_unknown_is_none(fake, client):
    fake.on("CommentGet", COMMENT_NOT_FOUND_BODY, {"data": {"comment": None}})
    assert await client.comment_get("nope") is None
    assert await client.comment_get("null-node") is None


async def test_client_comment_resolve(fake, client):
    fake.on("CommentResolve", {"data": {"commentResolve": {"success": True,
                                                           "comment": {"id": "c1"}}}})
    assert await client.comment_resolve("c1", "c2") is None
    assert fake.gql_calls("CommentResolve")[0].variables == {"id": "c1",
                                                             "resolvingCommentId": "c2"}


async def test_client_app_comments_only_viewer(fake, client):
    fake.on("IssueAppComments", {"data": {"issue": {"comments": {"nodes": [
        {"id": "c1", "body": "mine", "user": {"id": APP_USER}},
        {"id": "c2", "body": "human", "user": {"id": "human-1"}},
        {"id": "c3", "body": "bot?", "user": None},
    ]}}}})
    assert await client.app_comments("uuid-1") == [{"id": "c1", "body": "mine"}]
    call = fake.gql_calls("IssueAppComments")[0]
    assert call.variables == {"id": "uuid-1", "userId": APP_USER, "after": None}


async def test_team_states_not_cached(fake, client):
    # The directory caches (RET-121 spec §2.1): the client asks Linear every time.
    fake.on("TeamStates", {"data": {"team": {"states": {"nodes": [
        {"id": "s2", "name": "Done", "type": "completed", "position": 5},
        {"id": "s1", "name": "Todo", "type": "unstarted", "position": 1},
    ]}}}})
    want = [{"id": "s1", "name": "Todo", "type": "unstarted"},
            {"id": "s2", "name": "Done", "type": "completed"}]
    assert await client.team_states("t1") == want
    assert await client.team_states("t1") == want
    assert len(fake.gql_calls("TeamStates")) == 2
    assert fake.gql_calls("TeamStates")[0].variables == {"teamId": "t1"}


async def test_client_team_labels_team_and_workspace(fake, client):
    fake.on("TeamLabels", {"data": {"issueLabels": {"nodes": [
        {"id": "l1", "name": "Bug", "isGroup": False},
        {"id": "g1", "name": "Area", "isGroup": True},
        {"id": "l2", "name": "superpowers:plan", "isGroup": False},
    ]}}})
    assert await client.team_labels("t1") == [{"id": "l1", "name": "Bug"},
                                              {"id": "l2", "name": "superpowers:plan"}]
    assert fake.gql_calls("TeamLabels")[0].variables == {"teamId": "t1", "after": None}


# Shape of real Linear's answer for an unknown issue (live probe, app actor).
NOT_FOUND_BODY = {"data": None, "errors": [{
    "message": "Entity not found: Issue", "path": ["issue"],
    "extensions": {"code": "INPUT_ERROR", "type": "invalid input",
                   "userError": True, "userPresentableMessage": "Entity not found: Issue"}}]}


@pytest.mark.parametrize("ref", ["RET-404", "00000000-0000-0000-0000-000000000000", "garbage"])
async def test_client_entity_not_found_maps_to_not_found(fake, client, ref):
    fake.on("IssueGet", NOT_FOUND_BODY)
    with pytest.raises(LinearError) as ei:
        await client.issue_get(ref)
    assert ei.value.code == "NOT_FOUND" and ei.value.status == 200
    assert str(ei.value) == "Entity not found: Issue"


async def test_client_other_input_errors_keep_their_code(fake, client):
    fake.on("IssueUpdate", {"data": None, "errors": [{
        "message": "Argument Validation Error", "extensions": {"code": "INPUT_ERROR"}}]})
    with pytest.raises(LinearError) as ei:
        await client.issue_update("uuid-1", {"title": ""})
    assert ei.value.code == "INPUT_ERROR"


async def test_issue_get_sorts_children_by_sub_issue_sort_order(fake, client):
    def child(ident, sso, created="2026-11-01T00:00:00.000Z"):
        return {"id": f"u-{ident}", "identifier": ident, "title": ident, "createdAt": created,
                "subIssueSortOrder": sso, "state": {"type": "unstarted"}}
    # The order live Linear returned (RET-88:30, RET-87:150, ...), plus an unset and a tie.
    nodes = [child("RET-88", 30), child("RET-87", 150), child("RET-89", None),
             child("RET-86", 140), child("RET-85", 130), child("RET-84", 110),
             child("RET-91", 110, "2026-11-02T00:00:00.000Z")]
    fake.on("IssueGet", {"data": {"issue": {**ISSUE_NODE, "children": {"nodes": nodes}}}})
    i = await client.issue_get("RET-1")
    assert [c["identifier"] for c in i["children"]] == [
        "RET-88", "RET-84", "RET-91", "RET-85", "RET-86", "RET-87", "RET-89"]
    assert "createdAt" in fake.gql_calls("IssueGet")[0].json["query"]


def _page(nodes, cursor=None):
    return {"nodes": nodes, "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}}


async def test_issue_get_pages_children(fake, client):
    def child(ident, sso):
        return {"id": f"u-{ident}", "identifier": ident, "title": ident, "subIssueSortOrder": sso,
                "state": {"type": "unstarted"}, "creator": {"id": APP_USER}}
    fake.on("IssueGet", {"data": {"issue": {**ISSUE_NODE, "children": _page(
        [child("RET-2", 20)], "c1")}}})
    fake.on("IssueChildren",
            {"data": {"issue": {"children": _page([child("RET-3", 10)], "c2")}}},
            {"data": {"issue": {"children": _page([child("RET-4", 30)])}}})
    i = await client.issue_get("RET-1")
    assert [c["identifier"] for c in i["children"]] == ["RET-3", "RET-2", "RET-4"]
    assert i["children"][0]["creator"] == {"id": APP_USER}
    calls = fake.gql_calls("IssueChildren")
    assert [c.variables for c in calls] == [{"id": "uuid-1", "after": "c1"},
                                            {"id": "uuid-1", "after": "c2"}]
    assert "pageInfo { hasNextPage endCursor }" in fake.gql_calls("IssueGet")[0].json["query"]


async def test_client_app_comments_pages_oldest_first(fake, client):
    def c(cid, created, user=APP_USER):
        return {"id": cid, "body": cid, "createdAt": created, "user": {"id": user}}
    fake.on("IssueAppComments",
            {"data": {"issue": {"comments": _page([c("c3", "2026-11-03"), c("c2", "2026-11-02")],
                                                  "cur-1")}}},
            {"data": {"issue": {"comments": _page([c("c1", "2026-11-01"),
                                                   c("h1", "2026-11-00", user="human")])}}})
    assert await client.app_comments("uuid-1") == [
        {"id": "c1", "body": "c1"}, {"id": "c2", "body": "c2"}, {"id": "c3", "body": "c3"}]
    calls = fake.gql_calls("IssueAppComments")
    assert [call.variables["after"] for call in calls] == [None, "cur-1"]
    assert "pageInfo { hasNextPage endCursor }" in calls[0].json["query"]


async def test_client_team_labels_pages(fake, client):
    fake.on("TeamLabels",
            {"data": {"issueLabels": _page([{"id": "l1", "name": "Bug", "isGroup": False}],
                                           "cur-1")}},
            {"data": {"issueLabels": _page([{"id": "l2", "name": "Blocked", "isGroup": False}])}})
    assert await client.team_labels("t1") == [{"id": "l1", "name": "Bug"},
                                              {"id": "l2", "name": "Blocked"}]
    assert [c.variables["after"] for c in fake.gql_calls("TeamLabels")] == [None, "cur-1"]


async def test_client_teams_pages_workspace_connection(fake, client):
    # The app user is not a team member: viewer.teams is empty in production (P11),
    # so teams come from the root `teams` connection.
    fake.on("Teams",
            {"data": {"teams": _page([{"id": "t1", "key": "ENG", "name": "Eng"}], "cur-1")}},
            {"data": {"teams": _page([{"id": "t2", "key": "RET", "name": "Ret"}])}})
    assert await client.teams() == [{"id": "t1", "key": "ENG", "name": "Eng"},
                                    {"id": "t2", "key": "RET", "name": "Ret"}]
    calls = fake.gql_calls("Teams")
    assert [c.variables["after"] for c in calls] == [None, "cur-1"]
    assert "viewer" not in calls[0].json["query"]


async def test_client_paging_stops_at_cap(fake, client):
    from hermes_linear.linear_client import QUERY_TEAM_LABELS
    n = iter(range(100))

    def page(call):  # an endless connection
        return {"data": {"issueLabels": _page(
            [{"id": f"l{next(n)}", "name": "x", "isGroup": False} for _ in range(2)], "more")}}
    fake.on("TeamLabels", page)
    labels = await client._paged(QUERY_TEAM_LABELS, {"teamId": "t1"},
                                 lambda d: d.get("issueLabels"), cap=3)
    assert [lb["id"] for lb in labels] == ["l0", "l1", "l2"]
    assert len(fake.gql_calls("TeamLabels")) == 2


# -- directory lists (RET-121) -------------------------------------------


async def test_client_users_pages(fake, client):
    def u(uid, **kw):
        return {"id": uid, "name": uid.upper(), "displayName": uid, "email": f"{uid}@x",
                "app": False, "active": True, **kw}
    fake.on("Users",
            {"data": {"users": _page([u("ann")], "cur-1")}},
            {"data": {"users": _page([u("bot", app=True, email=None, active=False)])}})
    assert await client.users() == [
        {"id": "ann", "name": "ANN", "displayName": "ann", "email": "ann@x", "app": False,
         "active": True},
        {"id": "bot", "name": "BOT", "displayName": "bot", "email": "", "app": True,
         "active": False}]
    calls = fake.gql_calls("Users")
    assert [c.variables for c in calls] == [{"after": None}, {"after": "cur-1"}]
    q = calls[0].json["query"]
    assert "users(first: 250, after: $after)" in q
    assert "id name displayName email app active" in q
    assert "pageInfo { hasNextPage endCursor }" in q


async def test_client_cycles_marks_current_and_next(fake, client):
    def c(cid, number, starts, name=None):
        return {"id": cid, "number": number, "name": name, "startsAt": starts,
                "endsAt": starts.replace("-01T", "-08T")}
    fake.on("TeamCycles",
            {"data": {"team": {"activeCycle": {"id": "c2"}, "cycles": _page(
                [c("c3", 3, "2026-12-01T00:00:00.000Z"),
                 c("c1", 1, "2026-10-01T00:00:00.000Z", "First")], "cur-1")}}},
            {"data": {"team": {"activeCycle": {"id": "c2"}, "cycles": _page(
                [c("c2", 2, "2026-11-01T00:00:00.000Z"),
                 c("c4", 4, "2027-01-01T00:00:00.000Z")])}}})
    rows = await client.cycles("t1")
    assert rows == [
        {"id": "c1", "number": 1, "name": "First", "startsAt": "2026-10-01T00:00:00.000Z",
         "endsAt": "2026-10-08T00:00:00.000Z"},
        {"id": "c2", "number": 2, "name": "", "startsAt": "2026-11-01T00:00:00.000Z",
         "endsAt": "2026-11-08T00:00:00.000Z", "current": True},
        {"id": "c3", "number": 3, "name": "", "startsAt": "2026-12-01T00:00:00.000Z",
         "endsAt": "2026-12-08T00:00:00.000Z", "next": True},
        {"id": "c4", "number": 4, "name": "", "startsAt": "2027-01-01T00:00:00.000Z",
         "endsAt": "2027-01-08T00:00:00.000Z"}]
    calls = fake.gql_calls("TeamCycles")
    assert [x.variables for x in calls] == [{"teamId": "t1", "after": None},
                                            {"teamId": "t1", "after": "cur-1"}]
    q = calls[0].json["query"]
    assert "activeCycle { id }" in q and "cycles(first: 250, after: $after)" in q
    assert "id number name startsAt endsAt" in q


async def test_client_cycles_without_active_cycle(fake, client):
    fake.on("TeamCycles", {"data": {"team": {"activeCycle": None, "cycles": _page([
        {"id": "past", "number": 1, "name": "", "startsAt": "2000-01-01T00:00:00.000Z",
         "endsAt": "2000-01-08T00:00:00.000Z"},
        {"id": "later", "number": 3, "name": "", "startsAt": "2999-02-01T00:00:00.000Z",
         "endsAt": "2999-02-08T00:00:00.000Z"},
        {"id": "soon", "number": 2, "name": "", "startsAt": "2999-01-01T00:00:00.000Z",
         "endsAt": "2999-01-08T00:00:00.000Z"}])}}})
    rows = await client.cycles("t1")
    assert [(r["id"], r.get("current"), r.get("next")) for r in rows] == [
        ("past", None, None), ("soon", None, True), ("later", None, None)]


async def test_client_cycles_null_team(fake, client):
    fake.on("TeamCycles", {"data": {"team": None}})
    assert await client.cycles("t1") == []


async def test_client_projects_pages(fake, client):
    fake.on("Projects",
            {"data": {"projects": _page([{"id": "p1", "name": "Orion", "state": "started"}],
                                        "cur-1")}},
            {"data": {"projects": _page([{"id": "p2", "name": None, "state": None}])}})
    assert await client.projects() == [{"id": "p1", "name": "Orion", "state": "started"},
                                       {"id": "p2", "name": "", "state": ""}]
    calls = fake.gql_calls("Projects")
    assert [c.variables for c in calls] == [{"after": None}, {"after": "cur-1"}]
    assert "projects(first: 250, after: $after)" in calls[0].json["query"]
    assert "id name state" in calls[0].json["query"]


async def test_client_milestones_pages(fake, client):
    fake.on("ProjectMilestones",
            {"data": {"project": {"projectMilestones": _page([{"id": "m1", "name": "Beta"}],
                                                             "cur-1")}}},
            {"data": {"project": {"projectMilestones": _page([{"id": "m2", "name": "GA"}])}}})
    assert await client.milestones("p1") == [{"id": "m1", "name": "Beta"},
                                             {"id": "m2", "name": "GA"}]
    calls = fake.gql_calls("ProjectMilestones")
    assert [c.variables for c in calls] == [{"projectId": "p1", "after": None},
                                            {"projectId": "p1", "after": "cur-1"}]
    assert "projectMilestones(first: 250, after: $after)" in calls[0].json["query"]


# -- error detail (RET-119) ----------------------------------------------

#: Live-probe shape of Linear's complexity refusal.
COMPLEX_BODY = {"errors": [{"message": "Query too complex", "extensions": {
    "type": "invalid input", "code": "INPUT_ERROR", "statusCode": 400, "userError": True,
    "userPresentableMessage": "The query is too complex. Complexity: 18937750. "
                              "Maximum allowed complexity: 10000."}}]}


def test_first_error_reads_user_presentable_message():
    from hermes_linear.linear_client import _first_error

    assert _first_error(COMPLEX_BODY) == (
        "INPUT_ERROR", "Query too complex",
        "The query is too complex. Complexity: 18937750. Maximum allowed complexity: 10000.")
    assert _first_error({"errors": [{"message": "boom"}]}) == (None, "boom", None)
    assert _first_error({"data": {}}) == (None, "", None)


async def test_graphql_error_carries_detail(fake, client):
    fake.on("Viewer", Resp(400, COMPLEX_BODY))
    with pytest.raises(LinearError) as ei:
        await client.viewer_id()
    assert ei.value.code == "INPUT_ERROR"
    assert ei.value.detail.startswith("The query is too complex.")


# -- uploads and attachments (RET-133) -----------------------------------


def _upload_resp(fake, name="a1"):
    return {"data": {"fileUpload": {"success": True, "uploadFile": {
        "uploadUrl": f"{fake.url}/upload/{name}",
        "assetUrl": f"https://uploads.linear.app/{name}",
        "headers": [{"key": "x-goog-content-length-range", "value": "5,5"},
                    {"key": "Content-Disposition", "value": 'attachment; filename="x.png"'}],
    }}}}


async def test_file_upload_puts_bytes_without_bearer(fake, client):
    fake.on("FileUpload", _upload_resp(fake))
    url = await client.file_upload("x.png", "image/png", b"\x89PNG!")
    assert url == "https://uploads.linear.app/a1"
    (gql,) = fake.gql_calls("FileUpload")
    assert gql.variables == {"size": 5, "filename": "x.png", "contentType": "image/png"}
    assert gql.bearer == "tok-1"
    (put,) = fake.upload_calls()
    assert (put.method, put.path, put.body) == ("PUT", "/upload/a1", b"\x89PNG!")
    assert put.headers["Content-Type"] == "image/png"
    assert put.headers["Cache-Control"] == "public, max-age=31536000"
    assert put.headers["x-goog-content-length-range"] == "5,5"
    assert put.headers["Content-Disposition"] == 'attachment; filename="x.png"'
    assert "Authorization" not in put.headers


def test_upload_put_timeout_is_below_the_tool_budget():
    from hermes_linear.constants import PLAN_SYNC_TIMEOUT_S, UPLOAD_PUT_TIMEOUT_S

    assert UPLOAD_PUT_TIMEOUT_S < PLAN_SYNC_TIMEOUT_S


async def test_file_upload_put_uses_upload_put_timeout(fake, client, monkeypatch):
    """The PUT's own timeout fails it inside the tool's PLAN_SYNC_TIMEOUT_S budget."""
    from hermes_linear.constants import UPLOAD_PUT_TIMEOUT_S

    real, totals = aiohttp.ClientTimeout, []

    def spy(*a, **kw):
        totals.append(kw.get("total"))
        return real(*a, **kw)

    monkeypatch.setattr(aiohttp, "ClientTimeout", spy)
    fake.on("FileUpload", _upload_resp(fake))
    await client.file_upload("x.png", "image/png", b"\x89PNG!")
    assert UPLOAD_PUT_TIMEOUT_S in totals


async def test_file_upload_non_2xx_raises_upload_error(fake, client):
    from hermes_linear.linear_client import UploadError

    fake.on("FileUpload", _upload_resp(fake))
    fake.upload_status = 403
    with pytest.raises(UploadError) as ei:
        await client.file_upload("x.png", "image/png", b"\x89PNG!")
    assert ei.value.status == 403
    assert ei.value.code == "UPLOAD_FAILED"
    assert isinstance(ei.value, LinearError)


async def test_file_upload_unsuccessful_mutation_raises(fake, client):
    fake.on("FileUpload", {"data": {"fileUpload": {"success": False, "uploadFile": None}}})
    with pytest.raises(LinearError):
        await client.file_upload("x.png", "image/png", b"x")
    assert fake.upload_calls() == []


ATTACHMENT = {"id": "att-1", "url": "https://example.com/doc"}


async def test_attachment_create_input(fake, client):
    fake.on("AttachmentCreate",
            {"data": {"attachmentCreate": {"success": True, "attachment": ATTACHMENT}}},
            {"data": {"attachmentCreate": {"success": True, "attachment": ATTACHMENT}}},
            {"data": {"attachmentCreate": {"success": False, "attachment": None}}})
    got = await client.attachment_create("uuid-1", "x.png", "sub", "https://uploads.linear.app/a1")
    assert got == ATTACHMENT
    (call,) = fake.gql_calls("AttachmentCreate")
    assert call.variables == {"input": {"issueId": "uuid-1", "title": "x.png",
                                        "subtitle": "sub",
                                        "url": "https://uploads.linear.app/a1"}}
    await client.attachment_create("uuid-1", "t", None, "u")
    assert fake.gql_calls("AttachmentCreate")[1].variables["input"] == {
        "issueId": "uuid-1", "title": "t", "url": "u"}  # no subtitle key when None
    with pytest.raises(LinearError):
        await client.attachment_create("uuid-1", "t", None, "u")


async def test_attachment_link_url_input(fake, client):
    fake.on("AttachmentLinkURL",
            {"data": {"attachmentLinkURL": {"success": True, "attachment": ATTACHMENT}}},
            {"data": {"attachmentLinkURL": {"success": True, "attachment": ATTACHMENT}}},
            {"data": {"attachmentLinkURL": {"success": False, "attachment": None}}})
    assert await client.attachment_link_url("uuid-1", "https://example.com/doc", "Doc") \
        == ATTACHMENT
    assert await client.attachment_link_url("uuid-1", "https://example.com/doc", None) \
        == ATTACHMENT
    first, second = fake.gql_calls("AttachmentLinkURL")
    assert first.variables == {"issueId": "uuid-1", "url": "https://example.com/doc",
                               "title": "Doc"}
    assert second.variables == {"issueId": "uuid-1", "url": "https://example.com/doc",
                                "title": None}
    q = " ".join(first.json["query"].split())
    assert "attachmentLinkURL(issueId: $issueId, url: $url, title: $title)" in q
    with pytest.raises(LinearError):
        await client.attachment_link_url("uuid-1", "https://example.com/doc", None)


async def test_attachment_link_github_pr_input(fake, client):
    pr = "https://github.com/masha256/hermes-linear/pull/11"
    fake.on("AttachmentLinkGitHubPR",
            {"data": {"attachmentLinkGitHubPR": {"success": True,
                                                 "attachment": {"id": "att-2", "url": pr}}}},
            {"data": {"attachmentLinkGitHubPR": {"success": False, "attachment": None}}})
    assert await client.attachment_link_github_pr("uuid-1", pr) == {"id": "att-2", "url": pr}
    (call,) = fake.gql_calls("AttachmentLinkGitHubPR")
    assert call.variables == {"issueId": "uuid-1", "url": pr}
    q = " ".join(call.json["query"].split())
    assert "attachmentLinkGitHubPR(issueId: $issueId, url: $url)" in q
    with pytest.raises(LinearError):
        await client.attachment_link_github_pr("uuid-1", pr)


# -- relations (RET-141) -------------------------------------------------


def _rel(rid, type_, a, b):
    return {"id": rid, "type": type_, "issue": {"id": a}, "relatedIssue": {"id": b}}


async def test_issue_relations_both_directions(fake, client):
    fake.on("IssueRelations", {"data": {"issue": {
        "relations": {"nodes": [_rel("r1", "blocks", "i-1", "i-2")]},
        "inverseRelations": {"nodes": [_rel("r2", "related", "i-3", "i-1"),
                                       {"id": "r3", "type": "blocks", "issue": None,
                                        "relatedIssue": {"id": "i-1"}}]}}}})
    assert await client.issue_relations("RET-1") == [
        {"id": "r1", "type": "blocks", "issue_id": "i-1", "related_id": "i-2"},
        {"id": "r2", "type": "related", "issue_id": "i-3", "related_id": "i-1"},
        {"id": "r3", "type": "blocks", "issue_id": None, "related_id": "i-1"}]
    (call,) = fake.gql_calls("IssueRelations")
    assert call.variables == {"id": "RET-1"}
    q = " ".join(call.json["query"].split())
    assert "relations(first: 250) { nodes { id type issue { id } relatedIssue { id } } }" in q
    assert "inverseRelations(first: 250) { nodes { id type issue { id } relatedIssue { id } } }" in q


async def test_issue_relations_none(fake, client):
    fake.on("IssueRelations", {"data": {"issue": {"relations": {"nodes": []},
                                                  "inverseRelations": None}}})
    assert await client.issue_relations("i-1") == []


async def test_relation_create_input(fake, client):
    fake.on("IssueRelationCreate",
            {"data": {"issueRelationCreate": {"success": True, "issueRelation": {"id": "r9"}}}},
            {"data": {"issueRelationCreate": {"success": False, "issueRelation": None}}},
            {"data": {"issueRelationCreate": {"success": True, "issueRelation": None}}})
    assert await client.relation_create("i-1", "i-2", "duplicate") == "r9"
    (call,) = fake.gql_calls("IssueRelationCreate")
    assert call.variables == {"input": {"issueId": "i-1", "relatedIssueId": "i-2",
                                        "type": "duplicate"}}
    q = " ".join(call.json["query"].split())
    assert "issueRelationCreate(input: $input) { success issueRelation { id } }" in q
    with pytest.raises(LinearError):
        await client.relation_create("i-1", "i-2", "blocks")
    with pytest.raises(LinearError):
        await client.relation_create("i-1", "i-2", "blocks")


# -- documents and projects (RET-163) -------------------------------------

#: Live-probe shape of ``document(id: "000000000000")`` (2026-11-25).
DOC_NOT_FOUND_BODY = {"errors": [{
    "message": "Entity not found: Document", "path": ["document"],
    "extensions": {"type": "invalid input", "code": "INPUT_ERROR", "statusCode": 400,
                   "userError": True,
                   "userPresentableMessage": "Could not find referenced Document."}}],
    "data": None}

#: Live-probe shape of ``document(id: "dd7c3ea51183")`` (2026-11-25).
DOC_NODE = {"id": "2c967867-3320-47d0-91a0-075dc9b09b3f", "slugId": "dd7c3ea51183",
            "title": "RET-122 probe doc",
            "url": "https://linear.app/x/document/ret-122-probe-doc-dd7c3ea51183",
            "content": "# Probe v2", "updatedAt": "2026-11-25T20:38:32.055Z",
            "creator": {"name": "Neo"},
            "issue": {"id": "6e159ea5", "identifier": "RET-161", "title": "RET-148 live test 1"},
            "project": None}


def _q(call) -> str:
    return " ".join(call.json["query"].split())


PAGES_NONE = {"data": {"documents": {"nodes": []}}}


async def test_document_get_mapping(fake, client):
    fake.on("DocumentGet", {"data": {"document": DOC_NODE}},
            {"data": {"document": {**DOC_NODE, "issue": None, "creator": None,
                                   "project": {"id": "p1", "name": "Orion"}}}})
    fake.on("DocumentsFiltered", PAGES_NONE)
    assert await client.document_get("dd7c3ea51183") == {
        "id": DOC_NODE["id"], "title": "RET-122 probe doc", "url": DOC_NODE["url"],
        "content": "# Probe v2",
        "issue": {"id": "6e159ea5", "identifier": "RET-161", "title": "RET-148 live test 1"},
        "project": None, "creator": "Neo", "updated_at": "2026-11-25T20:38:32.055Z",
        "slug_id": "dd7c3ea51183", "content_id": None,
        "container": {"kind": "issue", "id": "6e159ea5", "name": "RET-161"},
        "parent": None, "pages": []}
    (call, *_) = fake.gql_calls("DocumentGet")
    assert call.variables == {"id": "dd7c3ea51183"}
    q = _q(call)
    for field in ("document(id: $id)", "content", "updatedAt", "creator { name }",
                  "issue { id identifier title }", "project { id name }"):
        assert field in q
    other = await client.document_get(DOC_NODE["id"])
    assert other["issue"] is None and other["creator"] is None
    assert other["project"] == {"id": "p1", "name": "Orion"}
    assert other["container"] == {"kind": "project", "id": "p1", "name": "Orion"}
    assert fake.gql_calls("DocumentInitiative") == []  # a container was found


#: ``document(id: "f8398335-…")`` as RET-310's probe shapes it: a project document with one
#: page; every container field the main query selects.
DOC_FULL = {**DOC_NODE, "slugId": "a1b2c3d4e5f6", "documentContentId": "dc-1",
            "issue": None, "project": None, "team": None, "cycle": None, "release": None,
            "parentDocument": None, "isWorkspaceLevel": False, "personalUser": None}


@pytest.mark.parametrize("fields, container", [
    ({"issue": {"id": "i1", "identifier": "RET-340", "title": "T"}},
     {"kind": "issue", "id": "i1", "name": "RET-340"}),
    ({"project": {"id": "p1", "name": "Orion"}}, {"kind": "project", "id": "p1", "name": "Orion"}),
    ({"team": {"id": "t1", "key": "RET", "name": "Retail"}},
     {"kind": "team", "id": "t1", "name": "RET"}),
    ({"cycle": {"id": "c1", "number": 7, "name": "Sprint 7"}},
     {"kind": "cycle", "id": "c1", "name": "Sprint 7"}),
    ({"cycle": {"id": "c1", "number": 7, "name": None}}, {"kind": "cycle", "id": "c1", "name": "7"}),
    ({"release": {"id": "r1", "name": "1.0"}}, {"kind": "release", "id": "r1", "name": "1.0"}),
    ({"isWorkspaceLevel": True}, {"kind": "workspace", "id": None, "name": None}),
    ({"personalUser": {"id": "u1", "name": "Mike"}},
     {"kind": "personal", "id": "u1", "name": "Mike"}),
])
async def test_document_get_container_kinds(fake, client, fields, container):
    fake.on("DocumentGet", {"data": {"document": {**DOC_FULL, **fields}}})
    fake.on("DocumentsFiltered", PAGES_NONE)
    got = await client.document_get("a1b2c3d4e5f6")
    assert got["container"] == container
    assert got["slug_id"] == "a1b2c3d4e5f6" and got["content_id"] == "dc-1"
    assert fake.gql_calls("DocumentInitiative") == []


@pytest.mark.parametrize("fields, kind", [
    ({"cycle": {"id": "c1", "number": 7, "name": "Sprint 7"}}, "cycle"),
    ({"release": {"id": "r1", "name": "1.0"}}, "release"),
    ({"issue": {"id": "i1", "identifier": "RET-340", "title": "T"}}, "issue"),
    ({"project": {"id": "p1", "name": "Orion"}}, "project"),
])
async def test_document_get_specific_container_beats_team(fake, client, fields, kind):
    """Ruling R6: a cycle (or release, issue, project) document also carries its team;
    the more specific container wins."""
    fake.on("DocumentGet", {"data": {"document": {
        **DOC_FULL, "team": {"id": "t1", "key": "RET", "name": "Retail"}, **fields}}})
    fake.on("DocumentsFiltered", PAGES_NONE)
    got = await client.document_get("a1b2c3d4e5f6")
    assert got["container"]["kind"] == kind


async def test_document_get_query_selects_containers_not_initiative(fake, client):
    fake.on("DocumentGet", {"data": {"document": {
        **DOC_FULL, "project": {"id": "p1", "name": "Orion"}}}})
    fake.on("DocumentsFiltered", PAGES_NONE)
    await client.document_get("a1b2c3d4e5f6")
    q = _q(fake.gql_calls("DocumentGet")[0])
    for field in ("slugId", "documentContentId", "team { id key name }",
                  "cycle { id number name }", "release { id name }",
                  "parentDocument { id title }", "isWorkspaceLevel", "personalUser { id name }"):
        assert field in q
    assert "initiative" not in q


async def test_document_get_parent_and_pages(fake, client):
    fake.on("DocumentGet", {"data": {"document": {
        **DOC_FULL, "project": {"id": "p1", "name": "Orion"},
        "parentDocument": {"id": "d0", "title": "Top"}}}})
    fake.on("DocumentsFiltered", {"data": {"documents": {"nodes": [
        {"id": "k1", "title": "Child", "url": "u"}, {"id": "k2", "title": None, "url": "u2"}]}}})
    got = await client.document_get("a1b2c3d4e5f6")
    assert got["parent"] == {"id": "d0", "title": "Top"}
    assert got["pages"] == [{"id": "k1", "title": "Child"}, {"id": "k2", "title": ""}]
    (pc,) = fake.gql_calls("DocumentsFiltered")
    # Pages by the resolved UUID (the ref may be a slug id), first 50.
    assert pc.variables == {"filter": {"parentDocument": {"id": {"eq": DOC_FULL["id"]}}},
                            "first": 50}
    assert "documents(filter: $filter, first: $first)" in _q(pc)


async def test_document_get_initiative_best_effort(fake, client):
    """No other container: the initiative is read separately; ``FORBIDDEN`` (no
    ``initiative:read`` scope) still yields kind ``initiative`` without id/name."""
    fake.on("DocumentGet", {"data": {"document": DOC_FULL}})
    fake.on("DocumentsFiltered", PAGES_NONE)
    fake.on("DocumentInitiative",
            {"data": {"document": {"initiative": {"id": "n1", "name": "Q1 bets"}}}},
            {"data": None, "errors": [{"message": "Forbidden", "path": ["document", "initiative"],
                                       "extensions": {"code": "FORBIDDEN"}}]},
            {"data": {"document": {"initiative": None}}})
    assert (await client.document_get("x"))["container"] == {
        "kind": "initiative", "id": "n1", "name": "Q1 bets"}
    forbidden = await client.document_get("x")
    assert forbidden["container"] == {"kind": "initiative", "id": None, "name": None}
    assert forbidden["title"] == "RET-122 probe doc"  # the read itself still succeeds
    assert (await client.document_get("x"))["container"] is None
    ic = fake.gql_calls("DocumentInitiative")[0]
    assert ic.variables == {"id": DOC_FULL["id"]}
    assert "initiative { id name }" in _q(ic)


async def test_document_get_initiative_other_errors_raise(fake, client):
    fake.on("DocumentGet", {"data": {"document": DOC_FULL}})
    fake.on("DocumentsFiltered", PAGES_NONE)
    fake.on("DocumentInitiative", {"errors": [{"message": "boom",
                                               "extensions": {"code": "INTERNAL_ERROR"}}]})
    with pytest.raises(LinearError) as ei:
        await client.document_get("x")
    assert ei.value.code == "INTERNAL_ERROR"


async def test_document_get_not_found_is_none(fake, client):
    fake.on("DocumentGet", Resp(400, DOC_NOT_FOUND_BODY), {"data": {"document": None}})
    assert await client.document_get("000000000000") is None
    assert await client.document_get("000000000000") is None


async def test_document_get_other_errors_raise(fake, client):
    fake.on("DocumentGet", {"errors": [{"message": "boom",
                                        "extensions": {"code": "INTERNAL_ERROR"}}]})
    with pytest.raises(LinearError) as ei:
        await client.document_get("x")
    assert ei.value.code == "INTERNAL_ERROR"


async def test_documents_on_issue_and_project(fake, client):
    docs = [{"id": "d1", "title": "Spec", "url": "https://e.test/d1", "creator": {"id": "u1"}},
            {"id": "d2", "title": None, "url": "https://e.test/d2", "creator": None}]
    fake.on("IssueDocuments", {"data": {"issue": {"documents": {"nodes": docs}}}})
    fake.on("ProjectDocuments", {"data": {"project": {"documents": {"nodes": docs[:1]}}}})
    row1 = {"id": "d1", "title": "Spec", "url": "https://e.test/d1", "creator_id": "u1"}
    assert await client.documents_on(issue_id="i-1") == [
        row1, {"id": "d2", "title": "", "url": "https://e.test/d2", "creator_id": None}]
    assert await client.documents_on(project_id="p-1") == [row1]
    (ic,) = fake.gql_calls("IssueDocuments")
    (pc,) = fake.gql_calls("ProjectDocuments")
    assert ic.variables == {"id": "i-1"} and pc.variables == {"id": "p-1"}
    assert "documents(first: 250) { nodes { id title url creator { id } } }" in _q(ic)
    assert "documents(first: 250) { nodes { id title url creator { id } } }" in _q(pc)


async def test_documents_on_needs_exactly_one_target(fake, client):
    for kw in ({}, {"issue_id": "i", "project_id": "p"}):
        with pytest.raises(ValueError):
            await client.documents_on(**kw)
    assert fake.gql_calls() == []


async def test_documents_on_null_issue_is_not_found(fake, client):
    fake.on("IssueDocuments", {"data": {"issue": None}})
    with pytest.raises(LinearError) as ei:
        await client.documents_on(issue_id="i-404")
    assert ei.value.code == "NOT_FOUND"


async def test_document_create_input(fake, client):
    ok = {"data": {"documentCreate": {"success": True, "document": {"id": "d9", "url": "u9"}}}}
    fake.on("DocumentCreate", ok)
    assert await client.document_create("Spec", "", issue_id="i-1", project_id=None) == {
        "id": "d9", "url": "u9"}
    assert await client.document_create("Plan", "# x", issue_id=None, project_id="p-1") == {
        "id": "d9", "url": "u9"}
    first, second = fake.gql_calls("DocumentCreate")
    assert first.variables == {"input": {"title": "Spec", "content": "", "issueId": "i-1"}}
    assert second.variables == {"input": {"title": "Plan", "content": "# x", "projectId": "p-1"}}
    assert "documentCreate(input: $input) { success document { id url } }" in _q(first)


async def test_document_create_unsuccessful_raises(fake, client):
    fake.on("DocumentCreate", {"data": {"documentCreate": {"success": False, "document": None}}},
            {"data": {"documentCreate": {"success": True, "document": None}}})
    for _ in range(2):
        with pytest.raises(LinearError):
            await client.document_create("t", "c", issue_id="i-1", project_id=None)


@pytest.mark.parametrize("kw, field", [
    ({"team_id": "t-1"}, "teamId"), ({"cycle_id": "c-1"}, "cycleId"),
    ({"release_id": "r-1"}, "releaseId"), ({"parent_id": "d-0"}, "parentDocumentId"),
    ({"issue_id": "i-1"}, "issueId"), ({"project_id": "p-1"}, "projectId")])
async def test_document_create_every_container(fake, client, kw, field):
    fake.on("DocumentCreate",
            {"data": {"documentCreate": {"success": True, "document": {"id": "d9", "url": "u9"}}}})
    assert await client.document_create("T", "c", **kw) == {"id": "d9", "url": "u9"}
    (call,) = fake.gql_calls("DocumentCreate")
    assert call.variables == {"input": {"title": "T", "content": "c",
                                        field: next(iter(kw.values()))}}


@pytest.mark.parametrize("kw", [
    {}, {"issue_id": None, "project_id": None},
    {"issue_id": "i", "project_id": "p"}, {"team_id": "t", "parent_id": "d"},
    {"cycle_id": "c", "release_id": "r"}])
async def test_document_create_needs_exactly_one_container(fake, client, kw):
    with pytest.raises(ValueError):
        await client.document_create("T", "c", **kw)
    assert fake.gql_calls() == []


@pytest.mark.parametrize("kind, filt", [
    ("team", {"team": {"id": {"eq": "x-1"}}}),
    ("cycle", {"cycle": {"id": {"eq": "x-1"}}}),
    ("release", {"release": {"id": {"eq": "x-1"}}}),
    ("parent", {"parentDocument": {"id": {"eq": "x-1"}}})])
async def test_documents_in_filtered_kinds(fake, client, kind, filt):
    fake.on("DocumentsFiltered", {"data": {"documents": {"nodes": [
        {"id": "d1", "title": "Spec", "url": "u1", "creator": {"id": "u"}},
        {"id": "d2", "title": None, "url": "u2", "creator": None}]}}})
    assert await client.documents_in(kind, "x-1") == [
        {"id": "d1", "title": "Spec", "url": "u1", "creator_id": "u"},
        {"id": "d2", "title": "", "url": "u2", "creator_id": None}]
    (call,) = fake.gql_calls("DocumentsFiltered")
    assert call.variables == {"filter": filt, "first": 250}
    assert "nodes { id title url creator { id } }" in _q(call)


async def test_documents_in_issue_project_and_wrapper(fake, client):
    docs = [{"id": "d1", "title": "Spec", "url": "u1", "creator": {"id": "u1"}}]
    fake.on("IssueDocuments", {"data": {"issue": {"documents": {"nodes": docs}}}})
    fake.on("ProjectDocuments", {"data": {"project": {"documents": {"nodes": docs}}}})
    row = {"id": "d1", "title": "Spec", "url": "u1", "creator_id": "u1"}
    assert await client.documents_in("issue", "i-1") == [row]
    assert await client.documents_in("project", "p-1") == [row]
    assert await client.documents_on(issue_id="i-1") == [row]
    assert [c.variables for c in fake.gql_calls("IssueDocuments")] == [{"id": "i-1"}] * 2
    assert fake.gql_calls("DocumentsFiltered") == []


async def test_documents_in_unknown_kind(fake, client):
    for kind in ("initiative", "workspace", ""):
        with pytest.raises(ValueError):
            await client.documents_in(kind, "x")
    assert fake.gql_calls() == []


async def test_releases(fake, client):
    fake.on("Releases", {"data": {"releases": {"nodes": [
        {"id": "r1", "name": "1.0"}, {"id": "r2", "name": None}]}}})
    assert await client.releases() == [{"id": "r1", "name": "1.0"}, {"id": "r2", "name": ""}]
    (call,) = fake.gql_calls("Releases")
    assert "releases(first: 250) { nodes { id name } }" in _q(call)


#: ``comment(id: "123f37b1-…")`` (live probe, RET-310): a reply on an issue's document.
COMMENT_DOC_ID = "123f37b1-deed-42af-bd9e-edd9d7844e55"
COMMENT_DOC_CONTENT_ID = "e99e5230-53b2-46b6-b2ed-7f218b77996a"
COMMENT_DOC_DOCUMENT: dict = {
    "id": "4d3986b1-fc0b-42a9-99d7-bc5a7db39ede", "title": "Probe doc on an issue",
    "url": "https://linear.app/x/document/probe-doc-on-an-issue-0123456789ab",
    "slugId": "0123456789ab", "issue": {"id": "iss-340", "identifier": "RET-340"}}


def _comment_doc_node(document: dict) -> dict:
    return {"id": COMMENT_DOC_ID,
            "documentContent": {"id": COMMENT_DOC_CONTENT_ID, "document": document}}


async def test_comment_document(fake, client):
    fake.on("CommentDocument", {"data": {"comment": _comment_doc_node(COMMENT_DOC_DOCUMENT)}},
            {"data": {"comment": _comment_doc_node({**COMMENT_DOC_DOCUMENT, "issue": None})}})
    doc = COMMENT_DOC_DOCUMENT
    assert await client.comment_document(COMMENT_DOC_ID) == {
        "id": doc["id"], "title": "Probe doc on an issue", "url": doc["url"],
        "slug_id": "0123456789ab", "content_id": COMMENT_DOC_CONTENT_ID,
        "issue_id": "iss-340", "identifier": "RET-340"}
    no_issue = await client.comment_document(COMMENT_DOC_ID)
    assert no_issue["issue_id"] is None and no_issue["identifier"] is None
    call = fake.gql_calls("CommentDocument")[0]
    assert call.variables == {"id": COMMENT_DOC_ID}
    assert ("documentContent { id document { id title url slugId issue { id identifier } } }"
            in _q(call))


async def test_comment_document_none_for_issue_comment_or_unknown(fake, client):
    fake.on("CommentDocument", {"data": {"comment": {"id": "c1", "documentContent": None}}},
            {"data": {"comment": {"id": "c2", "documentContent": {"id": "dc", "document": None}}}},
            COMMENT_NOT_FOUND_BODY, {"data": {"comment": None}})
    for cid in ("c1", "c2", "nope", "null-node"):
        assert await client.comment_document(cid) is None


async def test_comment_create_on_document(fake, client):
    fake.on("CommentCreate", {"data": {"commentCreate": {"success": True, "comment": {"id": "c9"}}}})
    assert await client.comment_create_on_document("dc-1", "re", "c1") == "c9"
    assert fake.gql_calls("CommentCreate")[0].variables == {
        "input": {"documentContentId": "dc-1", "body": "re", "parentId": "c1"}}


async def test_document_update_input(fake, client):
    fake.on("DocumentUpdate",
            {"data": {"documentUpdate": {"success": True, "document": {"id": "d1", "url": "u1"}}}})
    assert await client.document_update("d1", {"content": "new"}) == {"id": "d1", "url": "u1"}
    assert await client.document_update("d1", {"title": "T", "content": ""}) == {
        "id": "d1", "url": "u1"}
    first, second = fake.gql_calls("DocumentUpdate")
    assert first.variables == {"id": "d1", "input": {"content": "new"}}
    assert second.variables == {"id": "d1", "input": {"title": "T", "content": ""}}
    assert "documentUpdate(id: $id, input: $input) { success document { id url } }" in _q(first)


@pytest.mark.parametrize("fields", [
    {"trashed": True}, {"content": "x", "hiddenAt": "2026-01-01"}, {"issueId": "i-2"},
    {"projectId": "p-2"}, {}])
async def test_document_update_rejects_other_fields(fake, client, fields):
    with pytest.raises((AssertionError, ValueError)):
        await client.document_update("d1", fields)
    assert fake.gql_calls() == [] and fake.token_calls() == []


#: Live-probe shape of ``project(id: "d984ad14-…")`` (2026-11-25), plus one update.
PROJECT_NODE = {
    "id": "d984ad14", "name": "hermes linear test project",
    "url": "https://linear.app/x/project/hermes-linear-test-project-89f3ed63f44a",
    "status": {"name": "Backlog"}, "health": None, "lead": None, "targetDate": None,
    "externalLinks": {"nodes": [{"id": "l1", "label": "repo",
                                 "url": "https://github.com/masha256/hermes-linear"}]},
    "projectMilestones": {"nodes": [{"id": "m1", "name": "ret-122 probe",
                                     "targetDate": "2026-12-31"}]},
    "documents": {"nodes": [{"id": "d1", "title": "Spec", "url": "https://e.test/d1"}]},
    "projectUpdates": {"nodes": [
        {"id": "u1", "createdAt": "2026-11-01T00:00:00.000Z", "health": "onTrack",
         "body": "old", "user": {"name": "Mike"}},
        {"id": "u2", "createdAt": "2026-11-20T00:00:00.000Z", "health": "atRisk",
         "body": "new", "user": None}]},
}


async def test_project_detail_mapping(fake, client):
    fake.on("ProjectDetail", {"data": {"project": PROJECT_NODE}},
            {"data": {"project": {**PROJECT_NODE, "status": None,
                                  "lead": {"name": "Mike"}, "health": "offTrack",
                                  "targetDate": "2027-01-31"}}})
    assert await client.project_detail("d984ad14", 3) == {
        "id": "d984ad14", "name": "hermes linear test project", "url": PROJECT_NODE["url"],
        "state": "Backlog", "health": None, "lead": None, "target_date": None,
        "links": [{"id": "l1", "label": "repo",
                   "url": "https://github.com/masha256/hermes-linear"}],
        "milestones": [{"id": "m1", "name": "ret-122 probe", "target_date": "2026-12-31"}],
        "documents": [{"id": "d1", "title": "Spec", "url": "https://e.test/d1"}],
        "updates": [  # newest first, whatever Linear's order
            {"id": "u2", "created_at": "2026-11-20T00:00:00.000Z", "author": None,
             "health": "atRisk", "body": "new"},
            {"id": "u1", "created_at": "2026-11-01T00:00:00.000Z", "author": "Mike",
             "health": "onTrack", "body": "old"}],
    }
    (call,) = fake.gql_calls("ProjectDetail")
    assert call.variables == {"id": "d984ad14", "updates": 3, "withUpdates": True}
    q = _q(call)
    for field in ("project(id: $id)", "status { name }", "health", "lead { name }",
                  "targetDate", "externalLinks(first: 250) { nodes { id label url } }",
                  "projectMilestones(first: 250) { nodes { id name targetDate } }",
                  "documents(first: 250) { nodes { id title url } }",
                  "projectUpdates(first: $updates, orderBy: createdAt) @include(if: $withUpdates)",
                  "user { name }"):
        assert field in q
    other = await client.project_detail("d984ad14", 20)
    assert (other["state"], other["lead"], other["health"], other["target_date"]) == (
        None, "Mike", "offTrack", "2027-01-31")


async def test_project_detail_zero_updates_skips_the_connection(fake, client):
    """Linear refuses ``first: 0`` (live probe: "first must not be less than 1")."""
    node = {k: v for k, v in PROJECT_NODE.items() if k != "projectUpdates"}
    fake.on("ProjectDetail", {"data": {"project": node}})
    assert (await client.project_detail("d984ad14", 0))["updates"] == []
    (call,) = fake.gql_calls("ProjectDetail")
    assert call.variables == {"id": "d984ad14", "updates": 1, "withUpdates": False}


async def test_project_detail_null_is_not_found(fake, client):
    fake.on("ProjectDetail", {"data": {"project": None}})
    with pytest.raises(LinearError) as ei:
        await client.project_detail("p-404", 3)
    assert ei.value.code == "NOT_FOUND"


async def test_project_update_create_input(fake, client):
    fake.on("ProjectUpdateCreate", {"data": {"projectUpdateCreate": {
        "success": True, "projectUpdate": {"id": "pu1", "url": "https://e.test/pu1"}}}})
    assert await client.project_update_create("p-1", "All good", "onTrack") == {
        "id": "pu1", "url": "https://e.test/pu1"}
    (call,) = fake.gql_calls("ProjectUpdateCreate")
    assert call.variables == {"input": {"projectId": "p-1", "body": "All good",
                                        "health": "onTrack"}}
    assert ("projectUpdateCreate(input: $input) { success projectUpdate { id url } }"
            in _q(call))


async def test_project_update_omits_null_health(fake, client):
    fake.on("ProjectUpdateCreate", {"data": {"projectUpdateCreate": {
        "success": True, "projectUpdate": {"id": "pu1", "url": "u"}}}})
    await client.project_update_create("p-1", "Body", None)
    (call,) = fake.gql_calls("ProjectUpdateCreate")
    assert call.variables == {"input": {"projectId": "p-1", "body": "Body"}}
    assert "health" not in call.variables["input"]


async def test_milestone_create_input(fake, client):
    fake.on("ProjectMilestoneCreate", {"data": {"projectMilestoneCreate": {
        "success": True,
        "projectMilestone": {"id": "m9", "name": "Beta", "targetDate": "2026-12-31"}}}})
    assert await client.milestone_create("p-1", "Beta", "desc", "2026-12-31") == {
        "id": "m9", "name": "Beta", "target_date": "2026-12-31"}
    await client.milestone_create("p-1", "Beta", None, None)
    first, second = fake.gql_calls("ProjectMilestoneCreate")
    assert first.variables == {"input": {"projectId": "p-1", "name": "Beta",
                                         "description": "desc", "targetDate": "2026-12-31"}}
    assert second.variables == {"input": {"projectId": "p-1", "name": "Beta"}}
    assert ("projectMilestoneCreate(input: $input) { success projectMilestone "
            "{ id name targetDate } }") in _q(first)


async def test_milestone_update_input(fake, client):
    fake.on("ProjectMilestoneUpdate", {"data": {"projectMilestoneUpdate": {
        "success": True, "projectMilestone": {"id": "m1", "name": "GA", "targetDate": None}}}})
    assert await client.milestone_update("m1", {"name": "GA", "targetDate": None,
                                                "description": None}) == {
        "id": "m1", "name": "GA", "target_date": None}
    (call,) = fake.gql_calls("ProjectMilestoneUpdate")
    assert call.variables == {"id": "m1", "input": {"name": "GA", "targetDate": None,
                                                    "description": None}}
    assert ("projectMilestoneUpdate(id: $id, input: $input) { success projectMilestone "
            "{ id name targetDate } }") in _q(call)


@pytest.mark.parametrize("fields", [{"sortOrder": 1.0}, {"projectId": "p-2"}, {}])
async def test_milestone_update_rejects_other_fields(fake, client, fields):
    with pytest.raises((AssertionError, ValueError)):
        await client.milestone_update("m1", fields)
    assert fake.gql_calls() == []


#: Linear's refusal of a duplicate milestone name (brainstorm probe, RET-122).
DUP_MILESTONE_BODY = {"errors": [{"message": "name not unique", "extensions": {
    "type": "invalid input", "code": "INPUT_ERROR",
    "userPresentableMessage": "A project milestone called 'x' already exists on this project."}}],
    "data": None}


async def test_milestone_duplicate_name_error(fake, client):
    fake.on("ProjectMilestoneCreate", DUP_MILESTONE_BODY)
    with pytest.raises(LinearError) as ei:
        await client.milestone_create("p-1", "x", None, None)
    assert ei.value.code == "INPUT_ERROR"
    assert str(ei.value) == "name not unique"
    assert ei.value.detail == "A project milestone called 'x' already exists on this project."


async def test_project_link_create_input(fake, client):
    fake.on("EntityExternalLinkCreate", {"data": {"entityExternalLinkCreate": {
        "success": True, "entityExternalLink": {"id": "l9"}}}})
    assert await client.project_link_create("p-1", "https://e.test/r", "repo") == {"id": "l9"}
    # ``label`` is non-null in EntityExternalLinkCreateInput (introspection): the URL stands in.
    await client.project_link_create("p-1", "https://e.test/r", None)
    first, second = fake.gql_calls("EntityExternalLinkCreate")
    assert first.variables == {"input": {"projectId": "p-1", "url": "https://e.test/r",
                                         "label": "repo"}}
    assert second.variables == {"input": {"projectId": "p-1", "url": "https://e.test/r",
                                          "label": "https://e.test/r"}}
    q = _q(first)
    assert "entityExternalLinkCreate(input: $input) { success entityExternalLink { id } }" in q
    assert "initiativeId" not in q and "releaseId" not in q


async def test_issue_details_query_has_documents(fake, client):
    fake.on("IssueDetails", {"data": {"issue": DETAILS_NODE}})
    await client.issue_details("uuid-1")
    (call,) = fake.gql_calls("IssueDetails")
    assert "documents { nodes { id title url } }" in _q(call)
    fake.on("IssueGet", {"data": {"issue": ISSUE_NODE}})
    await client.issue_get("RET-1")  # QUERY_ISSUE_GET is not widened (spec §1.3)
    assert "documents" not in fake.gql_calls("IssueGet")[0].json["query"]


# -- RET-309 §5: chat context reads --------------------------------------


async def test_session_context_query(fake, client):
    meta = {"type": "comment", "agentSessionMetadata": {"sourceCommentId": "c1"}}
    fake.on("SessionContext", {"data": {"agentSession": {
        "context": [{"issueId": "i1"}], "sourceMetadata": meta}}})
    assert await client.session_context("sess-1") == {
        "context": [{"issueId": "i1"}], "sourceMetadata": meta}
    (call,) = fake.gql_calls("SessionContext")
    assert call.variables == {"id": "sess-1"}
    assert "agentSession(id: $id) { context sourceMetadata }" in _q(call)


async def test_session_context_missing_session_raises(fake, client):
    fake.on("SessionContext", {"data": {"agentSession": None}})
    with pytest.raises(LinearError):
        await client.session_context("sess-x")


async def test_issues_brief_query(fake, client):
    fake.on("IssuesBrief", {"data": {"issues": {"nodes": [
        {"id": "i1", "identifier": "RET-12", "title": "Fix login", "url": "https://x/RET-12",
         "state": {"name": "In Progress"}},
        {"id": "i2", "identifier": "RET-13", "title": None, "url": None, "state": None},
    ]}}})
    assert await client.issues_brief(["i1", "i2"]) == {
        "i1": {"id": "i1", "identifier": "RET-12", "title": "Fix login",
               "state": "In Progress", "url": "https://x/RET-12"},
        "i2": {"id": "i2", "identifier": "RET-13", "title": "", "state": "", "url": ""},
    }
    (call,) = fake.gql_calls("IssuesBrief")
    assert call.variables == {"ids": ["i1", "i2"]}
    assert ("issues(filter: {id: {in: $ids}}, first: 50) "
            "{ nodes { id identifier title url state { name } } }") in _q(call)


async def test_projects_brief_query(fake, client):
    fake.on("ProjectsBrief", {"data": {"projects": {"nodes": [
        {"id": "p1", "name": "hermes-linear", "url": "https://x/p",
         "status": {"name": "Started"}}]}}})
    assert await client.projects_brief(["p1", "p2"]) == {
        "p1": {"id": "p1", "name": "hermes-linear", "status": "Started", "url": "https://x/p"}}
    (call,) = fake.gql_calls("ProjectsBrief")
    assert call.variables == {"ids": ["p1", "p2"]}
    assert ("projects(filter: {id: {in: $ids}}, first: 50) "
            "{ nodes { id name url status { name } } }") in _q(call)


async def test_briefs_without_ids_make_no_request(fake, client):
    assert await client.issues_brief([]) == {}
    assert await client.projects_brief([]) == {}
    assert fake.gql_calls() == []


# -- initiatives (RET-311 spec §4; RET-354) ------------------------------


async def test_scopes_include_initiatives(fake, client):
    from hermes_linear import linear_client, setup_cli
    await client.token()
    (call,) = fake.token_calls()
    assert call.form["scope"] == (
        "read,write,app:mentionable,app:assignable,initiative:read,initiative:write")
    assert linear_client.SCOPES == call.form["scope"]
    assert setup_cli.SCOPES == (
        "read, write, app:mentionable, app:assignable, initiative:read, initiative:write")


SCOPE_FORBIDDEN = {"data": None, "errors": [{
    "message": "Invalid scope: `initiative:read` or `initiative:write` required for app user "
               "to read initiative data",
    "extensions": {"code": "FORBIDDEN"}}]}


async def test_missing_initiative_scope_maps(fake, client):
    """A FORBIDDEN naming the initiative scope is ``MISSING_SCOPE``; any other FORBIDDEN
    keeps its code."""
    fake.on("Initiatives", SCOPE_FORBIDDEN,
            {"errors": [{"message": "Forbidden", "extensions": {"code": "FORBIDDEN"}}]})
    with pytest.raises(LinearError) as ei:
        await client.initiatives()
    assert ei.value.code == "MISSING_SCOPE" and "initiative:read" in str(ei.value)
    with pytest.raises(LinearError) as ei:
        await client.initiatives()
    assert ei.value.code == "FORBIDDEN"


async def test_initiatives_all_pages_by_name(fake, client):
    def node(i, name, **kw):
        return {"id": i, "name": name, "status": "Active", "health": None, "targetDate": None,
                "owner": None, **kw}
    fake.on("Initiatives",
            {"data": {"initiatives": {"nodes": [node("n2", "beta"), node(
                "n1", "Alpha", status="Planned", health="atRisk", targetDate="2027-03-31",
                owner={"name": "Mike"})],
                "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}},
            {"data": {"initiatives": {"nodes": [node("n3", "Gamma", status="Completed")],
                                      "pageInfo": {"hasNextPage": False, "endCursor": None}}}})
    assert await client.initiatives() == [
        {"id": "n1", "name": "Alpha", "status": "Planned", "health": "atRisk",
         "owner": "Mike", "target_date": "2027-03-31"},
        {"id": "n2", "name": "beta", "status": "Active", "health": None, "owner": None,
         "target_date": None},
        {"id": "n3", "name": "Gamma", "status": "Completed", "health": None, "owner": None,
         "target_date": None}]
    first, second = fake.gql_calls("Initiatives")
    assert first.variables == {"after": None} and second.variables == {"after": "c1"}
    q = _q(first)
    for field in ("initiatives(first: 250, after: $after)", "status", "health", "targetDate",
                  "owner { name }", "pageInfo { hasNextPage endCursor }"):
        assert field in q


INITIATIVE_NODE = {
    "id": "n1", "name": "Q1 bets", "url": "https://linear.app/x/initiative/q1-bets",
    "status": "Active", "health": "onTrack", "targetDate": "2027-03-31",
    "owner": {"name": "Mike"}, "content": "The long overview", "description": "short",
    "parentInitiative": {"id": "n0", "name": "2027"},
    "subInitiatives": {"nodes": [{"id": "n5", "name": "Sub", "status": "Planned"}]},
    "projects": {"nodes": [{"id": "p1", "name": "Hermes", "status": {"name": "Started"}},
                           {"id": "p2", "name": "Orion", "status": None}]},
    "documents": {"nodes": [{"id": "d1", "title": "Brief", "url": "https://e.test/d1"}]},
    "initiativeUpdates": {"nodes": [
        {"id": "u1", "createdAt": "2026-11-01T00:00:00.000Z", "health": "onTrack",
         "body": "old", "url": "https://e.test/u1", "user": {"name": "Mike"}},
        {"id": "u2", "createdAt": "2026-12-01T00:00:00.000Z", "health": "atRisk",
         "body": "new", "url": "https://e.test/u2", "user": None}]},
}


async def test_initiative_detail_shape(fake, client):
    fake.on("InitiativeDetail", {"data": {"initiative": INITIATIVE_NODE}},
            {"data": {"initiative": {**INITIATIVE_NODE, "content": None, "owner": None,
                                     "parentInitiative": None, "initiativeUpdates": None}}})
    assert await client.initiative_detail("n1", 3) == {
        "id": "n1", "name": "Q1 bets", "url": INITIATIVE_NODE["url"], "status": "Active",
        "health": "onTrack", "owner": "Mike", "target_date": "2027-03-31",
        "description": "The long overview", "parent": {"id": "n0", "name": "2027"},
        "sub_initiatives": [{"id": "n5", "name": "Sub", "status": "Planned"}],
        "projects": [{"id": "p1", "name": "Hermes", "status": "Started"},
                     {"id": "p2", "name": "Orion", "status": None}],
        "documents": [{"id": "d1", "title": "Brief", "url": "https://e.test/d1"}],
        "updates": [  # newest first, whatever Linear's order
            {"id": "u2", "body": "new", "health": "atRisk", "author": None,
             "created_at": "2026-12-01T00:00:00.000Z", "url": "https://e.test/u2"},
            {"id": "u1", "body": "old", "health": "onTrack", "author": "Mike",
             "created_at": "2026-11-01T00:00:00.000Z", "url": "https://e.test/u1"}],
    }
    (call,) = fake.gql_calls("InitiativeDetail")
    assert call.variables == {"id": "n1", "updates": 3, "withUpdates": True}
    q = _q(call)
    for field in ("initiative(id: $id)", "url", "status", "health", "targetDate",
                  "owner { name }", "content", "description", "parentInitiative { id name }",
                  "subInitiatives(first: 250) { nodes { id name status } }",
                  "projects(first: 250) { nodes { id name status { name } } }",
                  "documents(first: 250) { nodes { id title url } }",
                  "initiativeUpdates(first: $updates, orderBy: createdAt) "
                  "@include(if: $withUpdates)",
                  "user { name }"):
        assert field in q, field
    other = await client.initiative_detail("n1", 0)
    assert other["description"] == "short"  # no overview: the short summary
    assert (other["owner"], other["parent"], other["updates"]) == (None, None, [])
    assert fake.gql_calls("InitiativeDetail")[1].variables == {
        "id": "n1", "updates": 1, "withUpdates": False}


async def test_initiative_detail_null_is_not_found(fake, client):
    fake.on("InitiativeDetail", {"data": {"initiative": None}})
    with pytest.raises(LinearError) as ei:
        await client.initiative_detail("n-404", 3)
    assert ei.value.code == "NOT_FOUND"


async def test_project_initiatives(fake, client):
    fake.on("ProjectInitiatives",
            {"data": {"project": {"initiatives": {"nodes": [{"id": "n1", "name": "Q1"}]}}}},
            {"data": {"project": None}})
    assert await client.project_initiatives("p-1") == [{"id": "n1", "name": "Q1"}]
    (call,) = fake.gql_calls("ProjectInitiatives")
    assert call.variables == {"id": "p-1"}
    assert "project(id: $id) { initiatives(first: 250) { nodes { id name } } }" in _q(call)
    with pytest.raises(LinearError) as ei:
        await client.project_initiatives("p-404")
    assert ei.value.code == "NOT_FOUND"


async def test_initiative_update_create_input(fake, client):
    ok = {"data": {"initiativeUpdateCreate": {
        "success": True, "initiativeUpdate": {"id": "iu1", "url": "https://e.test/iu1"}}}}
    fake.on("InitiativeUpdateCreate", ok, ok)
    assert await client.initiative_update_create("n1", "All good", "onTrack") == {
        "id": "iu1", "url": "https://e.test/iu1"}
    await client.initiative_update_create("n1", "Body", None)
    first, second = fake.gql_calls("InitiativeUpdateCreate")
    assert first.variables == {"input": {"initiativeId": "n1", "body": "All good",
                                         "health": "onTrack"}}
    assert second.variables == {"input": {"initiativeId": "n1", "body": "Body"}}
    assert ("initiativeUpdateCreate(input: $input) { success initiativeUpdate { id url } }"
            in _q(first))


async def test_document_initiative_missing_scope_is_unnamed(fake, client):
    """Ruling R2: on a token that predates the scopes the document read still answers,
    with an unnamed initiative container."""
    fake.on("DocumentGet", {"data": {"document": DOC_FULL}})
    fake.on("DocumentsFiltered", PAGES_NONE)
    fake.on("DocumentInitiative", SCOPE_FORBIDDEN)
    got = await client.document_get("x")
    assert got["container"] == {"kind": "initiative", "id": None, "name": None}
