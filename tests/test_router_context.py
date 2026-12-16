"""Router tests: data-change events, context collection, plain comments (spec §7.2–7.4)."""

from __future__ import annotations

import copy
import logging

import pytest

from conftest import load_fixture
from hermes_linear.constants import DESCRIPTION_SNIPPET
from hermes_linear.digest import HEADER, fold
from hermes_linear.models import (
    AddContext,
    AwaitDelegation,
    ContextItem,
    DocReply,
    Fatal,
    Ignore,
    LinkPR,
    SetMode,
)
from hermes_linear.router import RouterContext, document_targets, route
from hermes_linear.store import Store

APP = "00000000-0000-4000-8000-000000000001"
HUMAN = "00000000-0000-4000-8000-000000000006"
HANDLE = "hermestest"

LABELS = load_fixture("issue_update_labels")
STATE = load_fixture("issue_update_state")
DESCRIPTION = load_fixture("issue_update_description")
ISSUE_CREATE = load_fixture("issue_create_delegated")
TOPLEVEL = load_fixture("comment_create_toplevel_plain")
REPLY = load_fixture("comment_create_reply")
MENTION_ROOT = load_fixture("comment_create_mention_root")
PROJECT = load_fixture("project_update")

C_ISSUE = TOPLEVEL["data"]["issueId"]  # RET-61 (comments, labels)
S_ISSUE = STATE["data"]["id"]  # RET-62 (state, description)
PROJECT_ID = PROJECT["data"]["id"]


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
    return RouterContext(store=store, app_user_id=APP, allowed=_yes, app_user_handle=HANDLE)


def _delegate(store, issue_id, project_id=None):
    store.upsert_ticket(issue_id, project_id=project_id)
    store.set_mode(issue_id, "delegated", 1)


def _items(out):
    assert len(out) == 1 and isinstance(out[0], AddContext), out
    return out[0].items


def _human_project_event():
    ev = copy.deepcopy(PROJECT)  # the probe edit was made by the app user itself
    ev["actor"] = copy.deepcopy(LABELS["actor"])
    return ev


# ------------------------------------------------------------------- echo


async def test_echo_dropped(ctx, store):
    _delegate(store, C_ISSUE)
    ev = copy.deepcopy(LABELS)
    ev["actor"]["id"] = APP
    assert await route(ev, ctx) == [Ignore("echo")]
    ev = copy.deepcopy(TOPLEVEL)
    ev["data"]["userId"] = APP
    assert await route(ev, ctx) == [Ignore("echo")]
    ev = copy.deepcopy(REPLY)
    ev["data"]["user"]["id"] = APP
    assert await route(ev, ctx) == [Ignore("echo")]
    # the probe's project edit is itself an echo
    assert await route(copy.deepcopy(PROJECT), ctx) == [Ignore("echo")]
    assert store.pending_context(C_ISSUE) == []


# ------------------------------------------------------------------ Issue


async def test_label_change_on_delegated_is_context(ctx, store):
    _delegate(store, C_ISSUE)
    items = _items(await route(copy.deepcopy(LABELS), ctx))
    assert items == (
        ContextItem(
            issue_id=C_ISSUE, kind="issue", field="labels", old=None, new="+Feature",
            actor="Test User", at=LABELS["createdAt"],
        ),
    )


async def test_label_removed_names(ctx, store):
    _delegate(store, C_ISSUE)
    store.cache_label("L-old", "Bug")
    ev = copy.deepcopy(LABELS)
    ev["updatedFrom"]["labelIds"] = ["L-old", "L-gone"]
    (item,) = _items(await route(ev, ctx))
    assert item.new == "+Feature, -Bug, -(removed label)"


async def test_state_change_context_names(ctx, store):
    _delegate(store, S_ISSUE)
    (item,) = _items(await route(copy.deepcopy(STATE), ctx))
    assert (item.field, item.old, item.new) == ("state", "(previous)", "In Progress")
    store.cache_state(STATE["updatedFrom"]["stateId"], "Todo")
    (item,) = _items(await route(copy.deepcopy(STATE), ctx))
    assert (item.field, item.old, item.new) == ("state", "Todo", "In Progress")


async def test_description_truncated_800(ctx, store):
    _delegate(store, S_ISSUE)
    ev = copy.deepcopy(DESCRIPTION)
    ev["data"]["description"] = "x" * 5000
    (item,) = _items(await route(ev, ctx))
    assert item.field == "description" and item.old is None
    assert len(item.new) <= DESCRIPTION_SNIPPET and item.new.startswith("x" * 100)


async def test_title_priority_assignee_generic(ctx, store):
    _delegate(store, S_ISSUE)
    ev = copy.deepcopy(STATE)
    ev["updatedFrom"] = {"updatedAt": "t", "title": "Old title", "priority": 3,
                         "assigneeId": None, "sortOrder": 1, "subscriberIds": []}
    ev["data"]["priority"] = 1
    ev["data"]["priorityLabel"] = "Urgent"
    items = _items(await route(ev, ctx))
    got = {i.field: (i.old, i.new) for i in items}
    assert got["title"] == ("Old title", "Second test ticket for neo")
    assert got["priority"][1] == "Urgent"
    assert got["assignee"][1] == "Test User"
    assert set(got) == {"title", "priority", "assignee"}


async def test_edit_on_untouched_ignored(ctx, store):
    out = await route(copy.deepcopy(LABELS), ctx)
    assert len(out) == 1 and isinstance(out[0], Ignore)
    assert store.pending_context(C_ISSUE) == []
    # names are still cached for later
    assert store.label_name(LABELS["data"]["labels"][0]["id"]) == "Feature"


async def test_issue_create_already_delegated_caches_only(ctx, store):
    out = await route(copy.deepcopy(ISSUE_CREATE), ctx)
    assert not any(isinstance(d, (AddContext, AwaitDelegation, SetMode)) for d in out)
    t = store.ticket(ISSUE_CREATE["data"]["id"])
    assert t.project_id == ISSUE_CREATE["data"]["projectId"]
    assert store.state_name(ISSUE_CREATE["data"]["stateId"]) == "Todo"


async def test_issue_moved_out_of_project_clears_project(ctx, store):
    _delegate(store, S_ISSUE, PROJECT_ID)
    ev = copy.deepcopy(STATE)
    ev["updatedFrom"] = {"updatedAt": "t", "projectId": PROJECT_ID}
    ev["data"]["projectId"] = None
    ev["data"].pop("project")
    await route(ev, ctx)
    assert store.ticket(S_ISSUE).project_id is None
    assert store.delegated_in_project(PROJECT_ID) == []


async def test_denied_actor_context_dropped(store):
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no, app_user_handle=HANDLE)
    _delegate(store, C_ISSUE)
    out = await route(copy.deepcopy(LABELS), ctx)
    assert len(out) == 1 and isinstance(out[0], Ignore)
    out = await route(copy.deepcopy(TOPLEVEL), ctx)
    assert len(out) == 1 and isinstance(out[0], Ignore)
    store.record_session("s", C_ISSUE, "other-root", "delegation")
    out = await route(copy.deepcopy(REPLY), ctx)
    assert len(out) == 1 and isinstance(out[0], Ignore)


async def test_bot_issue_edit_is_context_without_allowlist(store):
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no)
    _delegate(store, C_ISSUE)
    ev = copy.deepcopy(LABELS)
    ev["actor"] = {"id": "integration-1", "name": "GitHub", "type": "integration"}
    (item,) = _items(await route(ev, ctx))
    assert item.actor == "GitHub"


# ---------------------------------------------------------------- Comment


async def test_toplevel_human_comment_on_delegated_is_context(ctx, store):
    """RET-108: only the agent's own threads drive it; a plain top-level comment is context."""
    _delegate(store, C_ISSUE)
    (item,) = _items(await route(copy.deepcopy(TOPLEVEL), ctx))
    assert (item.issue_id, item.kind, item.field, item.new) == (
        C_ISSUE, "comment", "comment", "top-level comment with no mention")
    assert item.actor == "Test User" and item.at == TOPLEVEL["createdAt"]


async def test_toplevel_comment_on_untouched_ignored(ctx, store):
    out = await route(copy.deepcopy(TOPLEVEL), ctx)
    assert len(out) == 1 and isinstance(out[0], Ignore)


async def test_mention_comment_ignored(ctx, store):
    _delegate(store, C_ISSUE)
    assert await route(copy.deepcopy(MENTION_ROOT), ctx) == [Ignore("mention comment")]
    for body in (f"hey @HermesTest please", f"cc {APP}",
                 "see https://linear.app/example-workspace/profiles/hermestest"):
        ev = copy.deepcopy(TOPLEVEL)
        ev["data"]["body"] = body
        assert await route(ev, ctx) == [Ignore("mention comment")], body
    # word-bounded: a longer handle is not a mention
    ev = copy.deepcopy(TOPLEVEL)
    ev["data"]["body"] = "ask @hermestester instead"
    assert isinstance((await route(ev, ctx))[0], AddContext)


async def test_router_context_handle_optional(store):
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_yes)
    assert ctx.app_user_handle is None


async def test_reply_in_session_thread_dropped_from_context(ctx, store):
    """Review Focus 2: the reply already arrived as `prompted`."""
    _delegate(store, C_ISSUE)
    store.record_session("sess-1", C_ISSUE, REPLY["data"]["parentId"], "mention")
    assert await route(copy.deepcopy(REPLY), ctx) == [Ignore("session thread")]
    assert store.pending_context(C_ISSUE) == []


async def test_reply_in_other_thread_is_context(ctx, store):
    _delegate(store, C_ISSUE)
    store.record_session("sess-1", C_ISSUE, "some-other-root", "delegation")
    (item,) = _items(await route(copy.deepcopy(REPLY), ctx))
    assert (item.kind, item.field, item.new) == ("comment", "reply", "second reply in thread")
    assert item.actor == "Test User" and item.at == REPLY["createdAt"]


async def test_reply_body_truncated(ctx, store):
    _delegate(store, C_ISSUE)
    ev = copy.deepcopy(REPLY)
    ev["data"]["body"] = "y" * 3000
    (item,) = _items(await route(ev, ctx))
    assert len(item.new) <= DESCRIPTION_SNIPPET


async def test_bot_comment_context_only(ctx, store):
    _delegate(store, C_ISSUE)
    ev = copy.deepcopy(TOPLEVEL)
    ev["data"]["botActor"] = {"id": "bot-1", "name": "GitHub", "type": "github"}
    (item,) = _items(await route(ev, ctx))
    assert (item.kind, item.new) == ("comment", "top-level comment with no mention")


async def test_comment_update_and_remove_ignored(ctx, store):
    _delegate(store, C_ISSUE)
    for action in ("update", "remove"):
        ev = copy.deepcopy(TOPLEVEL)
        ev["action"] = action
        out = await route(ev, ctx)
        assert len(out) == 1 and isinstance(out[0], Ignore)


# ------------------------------------------------------------- Attachment


async def test_attachment_is_context(ctx, store):
    _delegate(store, C_ISSUE)
    ev = {
        "type": "Attachment", "action": "create", "createdAt": "2026-11-21T21:00:00Z",
        "actor": copy.deepcopy(LABELS["actor"]),
        "data": {"id": "A1", "issueId": C_ISSUE, "title": "PR #12",
                 "url": "https://github.com/x/y/pull/12", "updatedAt": "t"},
    }
    out = await route(ev, ctx)  # a PR URL: a LinkPR follows (RET-308 §3.2, tested below)
    (item,) = _items(out[:1])
    assert (item.kind, item.field, item.new) == (
        "attachment", "link", "PR #12 https://github.com/x/y/pull/12")


# PR attachment webhooks (RET-308 spec §3.2)

PR_URL = "https://github.com/x/y/pull/12"


def _pr_event(action="create", url=PR_URL, actor=None):
    return {
        "type": "Attachment", "action": action, "createdAt": "2026-11-21T21:00:00Z",
        "actor": actor if actor is not None else copy.deepcopy(LABELS["actor"]),
        "data": {"id": "A1", "issueId": C_ISSUE, "title": "PR #12", "url": url,
                 "updatedAt": "t"},
    }


async def test_pr_attachment_create_links_pr(ctx, store):
    _delegate(store, C_ISSUE)
    out = await route(_pr_event(), ctx)
    assert len(out) == 2 and isinstance(out[0], AddContext)
    assert out[1] == LinkPR(C_ISSUE, PR_URL)


@pytest.mark.parametrize("action,url", [
    ("update", PR_URL),
    ("create", "https://github.com/x/y/issues/12"),
    ("create", "https://example.test/pull/12"),
    ("create", None),
])
async def test_attachment_without_link_pr(ctx, store, action, url):
    _delegate(store, C_ISSUE)
    out = await route(_pr_event(action, url), ctx)
    assert len(out) == 1 and isinstance(out[0], AddContext)


async def test_pr_attachment_denied_actor_gets_nothing(store):
    _delegate(store, C_ISSUE)
    denied = RouterContext(store=store, app_user_id=APP, allowed=_no, app_user_handle=HANDLE)
    out = await route(_pr_event(), denied)
    assert len(out) == 1 and isinstance(out[0], Ignore)


async def test_pr_attachment_not_delegated_or_echo_ignored(ctx, store):
    out = await route(_pr_event(), ctx)  # not delegated
    assert len(out) == 1 and isinstance(out[0], Ignore)
    _delegate(store, C_ISSUE)
    out = await route(_pr_event(actor={"id": APP, "name": "Hermes"}), ctx)
    assert len(out) == 1 and isinstance(out[0], Ignore)  # the app's own attach: an echo


# ---------------------------------------------------------------- Project


async def test_project_update_fans_out(ctx, store):
    _delegate(store, "I-a", PROJECT_ID)
    _delegate(store, "I-b", PROJECT_ID)
    store.upsert_ticket("I-c", project_id=PROJECT_ID)  # not delegated
    items = _items(await route(_human_project_event(), ctx))
    assert sorted(i.issue_id for i in items) == ["I-a", "I-b"]
    assert all(i.project == "Valkyrie" and i.kind == "project" for i in items)
    assert all(i.field == "description" for i in items)
    assert items[0].new.startswith("Hermes Linear channel plugin")


async def test_project_update_without_delegated_tickets_ignored(ctx, store):
    out = await route(_human_project_event(), ctx)
    assert len(out) == 1 and isinstance(out[0], Ignore)


async def test_project_status_post_fans_out(ctx, store):
    _delegate(store, "I-a", PROJECT_ID)
    _delegate(store, "I-b", PROJECT_ID)
    ev = {
        "type": "ProjectUpdate", "action": "create", "createdAt": "2026-11-21T22:00:00Z",
        "actor": copy.deepcopy(LABELS["actor"]),
        "data": {"id": "PU1", "body": "z" * 2000, "health": "onTrack",
                 "projectId": PROJECT_ID,
                 "project": {"id": PROJECT_ID, "name": "Valkyrie"},
                 "userId": HUMAN, "user": {"id": HUMAN, "name": "Test User"}},
    }
    items = _items(await route(ev, ctx))
    assert sorted(i.issue_id for i in items) == ["I-a", "I-b"]
    assert all(i.field == "status post" and i.project == "Valkyrie" for i in items)
    assert all(len(i.new) <= DESCRIPTION_SNIPPET for i in items)


# -------------------------------------------------- review fixes (round 1)


def _no_actor_toplevel():
    ev = copy.deepcopy(TOPLEVEL)
    ev.pop("actor", None)
    return ev


async def test_null_actor_comment_is_human_and_checked(store):
    _delegate(store, C_ISSUE)
    seen = []

    async def allow(uid):
        seen.append(uid)
        return True

    ctx = RouterContext(store=store, app_user_id=APP, allowed=allow, app_user_handle=HANDLE)
    (item,) = _items(await route(_no_actor_toplevel(), ctx))
    assert item.kind == "comment" and seen == [HUMAN]
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no, app_user_handle=HANDLE)
    assert await route(_no_actor_toplevel(), ctx) == [Ignore("denied actor")]
    assert store.pending_context(C_ISSUE) == []


async def test_external_user_context_dropped_when_not_allowed(store):
    async def only_human(uid):
        return uid == HUMAN

    ctx = RouterContext(store=store, app_user_id=APP, allowed=only_human, app_user_handle=HANDLE)
    _delegate(store, C_ISSUE)
    ev = copy.deepcopy(LABELS)
    ev["actor"] = {"id": "ext-1", "name": "Slack person", "type": "externalUser"}
    assert await route(ev, ctx) == [Ignore("denied actor")]
    ev = copy.deepcopy(TOPLEVEL)
    ev["actor"] = {"id": "ext-1", "name": "Slack person", "type": "externalUser"}
    ev["data"]["userId"] = None
    ev["data"].pop("user", None)
    assert await route(ev, ctx) == [Ignore("denied actor")]


async def test_explicit_bot_context_exempt(store):
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no, app_user_handle=HANDLE)
    _delegate(store, C_ISSUE)
    for actor_type in ("integration", "oauthClient"):
        ev = copy.deepcopy(LABELS)
        ev["actor"] = {"id": "bot-1", "name": "GitHub", "type": actor_type}
        (item,) = _items(await route(ev, ctx))
        assert item.field == "labels"
        # a top-level comment by an explicit bot is context
        ev = copy.deepcopy(TOPLEVEL)
        ev["actor"] = {"id": "bot-1", "name": "GitHub", "type": actor_type}
        (item,) = _items(await route(ev, ctx))
        assert item.kind == "comment"
    # botActor alone (actor absent) is an explicit bot signal too
    ev = copy.deepcopy(LABELS)
    ev.pop("actor")
    ev["botActor"] = {"id": "b", "name": "Automation", "type": "workflow"}
    assert isinstance((await route(ev, ctx))[0], AddContext)


_INTEGRATION = {"id": "bot-1", "name": "GitHub", "type": "integration"}


async def test_issue_created_by_bot_human_edit_still_checked(store):
    # Issue ``data.botActor`` is "the bot that created the issue", not who
    # triggered this update: a human editing it must still pass the allowlist.
    _delegate(store, C_ISSUE)
    ev = copy.deepcopy(LABELS)
    assert ev["actor"]["type"] == "user"
    ev["data"]["botActor"] = dict(_INTEGRATION)
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no, app_user_handle=HANDLE)
    assert await route(copy.deepcopy(ev), ctx) == [Ignore("denied actor")]
    assert store.pending_context(C_ISSUE) == []
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_yes, app_user_handle=HANDLE)
    (item,) = _items(await route(copy.deepcopy(ev), ctx))
    assert item.actor == LABELS["actor"]["name"] and item.actor != "GitHub"


def _attachment_event():
    return {
        "type": "Attachment", "action": "create", "createdAt": "2026-11-21T21:00:00Z",
        "actor": copy.deepcopy(LABELS["actor"]),
        "data": {"id": "A1", "issueId": C_ISSUE, "title": "PR #12",
                 "url": "https://github.com/x/y/pull/12", "updatedAt": "t"},
    }


def _project_update_event():
    return {
        "type": "ProjectUpdate", "action": "create", "createdAt": "2026-11-21T22:00:00Z",
        "actor": copy.deepcopy(LABELS["actor"]),
        "data": {"id": "PU1", "body": "status", "projectId": PROJECT_ID,
                 "project": {"id": PROJECT_ID, "name": "Valkyrie"},
                 "userId": HUMAN, "user": {"id": HUMAN, "name": "Test User"}},
    }


@pytest.mark.parametrize("make", [_attachment_event, _human_project_event, _project_update_event],
                         ids=["Attachment", "Project", "ProjectUpdate"])
async def test_entity_bot_actor_not_exempt_for_non_comment(store, make):
    _delegate(store, C_ISSUE, PROJECT_ID)
    ev = make()
    ev["data"]["botActor"] = dict(_INTEGRATION)
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no, app_user_handle=HANDLE)
    assert await route(ev, ctx) == [Ignore("denied actor")]
    # event-level botActor is still an explicit bot signal
    ev = make()
    ev["botActor"] = dict(_INTEGRATION)
    assert isinstance((await route(ev, ctx))[0], AddContext)


async def test_echo_issue_update_still_refreshes_cache(ctx, store):
    _delegate(store, S_ISSUE)
    ev = copy.deepcopy(STATE)
    ev["actor"]["id"] = APP
    ev["data"]["state"] = {"id": "st-done", "name": "Done", "type": "completed"}
    ev["data"]["projectId"] = PROJECT_ID
    assert await route(ev, ctx) == [Ignore("echo")]
    t = store.ticket(S_ISSUE)
    assert t.state_type == "completed" and t.project_id == PROJECT_ID
    assert store.state_name("st-done") == "Done"
    assert store.pending_context(S_ISSUE) == []


async def test_raw_id_fields_not_forwarded(ctx, store):
    _delegate(store, S_ISSUE, PROJECT_ID)
    ev = copy.deepcopy(STATE)
    ev["updatedFrom"] = {"updatedAt": "t", "cycleId": "c-old", "teamId": "t-old",
                         "parentId": None, "lastUpdateId": "u-old"}
    ev["data"].update({"cycleId": "c-new", "teamId": "t-new", "parentId": "p-1"})
    assert await route(ev, ctx) == []
    # a status post also emits a Project update (lastUpdateId + health): not context
    ev = _human_project_event()
    ev["updatedFrom"] = {"updatedAt": "t", "lastUpdateId": "u-old", "health": "atRisk"}
    ev["data"].update({"lastUpdateId": "u-new", "health": "onTrack"})
    out = await route(ev, ctx)
    assert out == [Ignore("no meaningful project change")]
    # health on its own is still a real change
    ev["updatedFrom"] = {"updatedAt": "t", "health": "atRisk"}
    (item,) = _items(await route(ev, ctx))
    assert (item.field, item.old, item.new) == ("health", "atRisk", "onTrack")


# ------------------------------------------------------------ misc types


async def test_oauth_revoked_fatal(ctx):
    out = await route({"type": "OAuthApp", "action": "revoked", "data": {}}, ctx)
    assert out == [Fatal("oauth app revoked")]


async def test_notifications_ignored(ctx):
    for t in ("AppUserNotification", "PermissionChange"):
        out = await route({"type": t, "action": "create", "data": {}}, ctx)
        assert len(out) == 1 and isinstance(out[0], Ignore)


# ------------------------------------------------- document comments (RET-343)

DOC_ID = "4d3986b1-fc0b-42a9-99d7-bc5a7db39ede"
CONTENT_ID = "e99e5230-53b2-46b6-b2ed-7f218b77996a"
DOC_COMMENT = "af26788f-0000-4000-8000-000000000001"
DOC_REPLY = "123f37b1-0000-4000-8000-000000000002"
DOC_SLUG = "5f3e2a1b9c8d"
DOC_TITLE = "Probe doc on an issue"
DOC_ISSUE = "00000000-0000-4000-8000-0000000000d1"  # RET-1: the document's issue
OWNER = "00000000-0000-4000-8000-0000000000d2"      # RET-2: created it (created_documents)
QUOTED = "the selected text"
MENTION_BODY = f"@{HANDLE} `what do you think?`"
DOC = {"id": DOC_ID, "title": DOC_TITLE, "url": f"https://linear.app/x/document/{DOC_SLUG}",
       "slug_id": DOC_SLUG, "content_id": CONTENT_ID, "issue_id": DOC_ISSUE,
       "identifier": "RET-1"}
ONE = "Noted. RET-1 picks this up on its next turn."
NONE_TEXT = "I work from tickets: delegate one to me or @mention me on an issue."


class _Docs:
    """A ``RouterContext.document_of`` stand-in: records the comment ids it is asked for."""

    def __init__(self, doc=DOC, exc=None):
        self.doc, self.exc, self.calls = doc, exc, []

    async def __call__(self, comment_id):
        self.calls.append(comment_id)
        if self.exc is not None:
            raise self.exc
        return copy.deepcopy(self.doc)


def _doc_comment(body=MENTION_BODY, *, cid=DOC_COMMENT, quoted=QUOTED, parent=None):
    """A document comment as spec §Facts measured it: no issue, ``documentContentId`` set."""
    ev = copy.deepcopy(REPLY)
    ev["url"] = f"https://linear.app/example-workspace/document/probe-{DOC_SLUG}#comment-{cid[:8]}"
    data = ev["data"]
    data.pop("issue")
    data.update({"id": cid, "body": body, "issueId": None, "parentId": parent,
                 "quotedText": quoted, "documentContentId": CONTENT_ID})
    return ev


def _embed(ev, issue=DOC_ISSUE):
    ev["data"]["documentContent"] = {"id": CONTENT_ID, "document": {
        "id": DOC_ID, "title": DOC_TITLE, "slugId": DOC_SLUG,
        "issue": {"id": issue, "identifier": "RET-1"} if issue else None}}
    return ev


def _doc_ctx(store, docs=None, allowed=_yes):
    return RouterContext(store=store, app_user_id=APP, allowed=allowed,
                         app_user_handle=HANDLE, document_of=docs or _Docs())


def _tickets(store, *, issue=True, owner=False, record=True):
    store.upsert_ticket(DOC_ISSUE, identifier="RET-1")
    store.upsert_ticket(OWNER, identifier="RET-2")
    if issue:
        store.set_mode(DOC_ISSUE, "delegated", 1)
    if owner:
        store.set_mode(OWNER, "delegated", 1)
    if record:
        store.record_document(OWNER, DOC_ID)


def _doc_items(out):
    adds = [d for d in out if isinstance(d, AddContext)]
    assert len(adds) == 1, out
    return adds[0].items


def _doc_replies(out):
    return [d for d in out if isinstance(d, DocReply)]


async def test_document_targets_r1(store):
    _tickets(store, issue=True, owner=True)
    assert document_targets(store, DOC_ID, DOC_ISSUE) == [DOC_ISSUE, OWNER]
    assert document_targets(store, DOC_ID, None) == [OWNER]
    assert document_targets(store, "other-doc", DOC_ISSUE) == [DOC_ISSUE]
    store.set_mode(OWNER, "untouched", 1)
    assert document_targets(store, DOC_ID, DOC_ISSUE) == [DOC_ISSUE]
    store.set_mode(DOC_ISSUE, "mention", 1)
    assert document_targets(store, DOC_ID, DOC_ISSUE) == []
    assert document_targets(store, DOC_ID, "unknown-issue") == []
    # the owner is the document's issue: one target
    store.set_mode(OWNER, "delegated", 1)
    assert document_targets(store, DOC_ID, OWNER) == [OWNER]


@pytest.mark.parametrize("issue,owner,record,expected", [
    (True, False, True, [DOC_ISSUE]),          # doc on a delegated ticket
    (False, True, True, [OWNER]),              # recorded owner only
    (True, True, True, [DOC_ISSUE, OWNER]),    # both different: R1 order
    (True, False, False, [DOC_ISSUE]),         # no owner recorded
])
async def test_document_comment_targets(store, issue, owner, record, expected):
    _tickets(store, issue=issue, owner=owner, record=record)
    out = await route(_doc_comment("plain words"), _doc_ctx(store))
    assert [i.issue_id for i in _doc_items(out)] == expected
    assert _doc_replies(out) == []


async def test_document_comment_owner_is_the_issue_once(store):
    _tickets(store, issue=True, record=False)
    store.record_document(DOC_ISSUE, DOC_ID)
    out = await route(_doc_comment("plain words"), _doc_ctx(store))
    assert [i.issue_id for i in _doc_items(out)] == [DOC_ISSUE]


async def test_document_comment_not_routed(store):
    _tickets(store, issue=False, owner=False)
    out = await route(_doc_comment("plain words"), _doc_ctx(store))
    assert out == [Ignore("document not routed")]
    assert store.pending_context(DOC_ISSUE) == [] and store.pending_context(OWNER) == []


async def test_document_comment_item_fields(store):
    _tickets(store)
    ev = _doc_comment("plain words")
    (item,) = _doc_items(await route(ev, _doc_ctx(store)))
    assert item == ContextItem(
        issue_id=DOC_ISSUE, kind="document", field="comment", old=QUOTED, new="plain words",
        actor="Test User", at=ev["createdAt"], document=DOC_TITLE,
        ref=f"{DOC_COMMENT} on {DOC_SLUG}")


async def test_document_comment_fields_reply_and_mention(store):
    _tickets(store)
    ctx = _doc_ctx(store)
    (item,) = _doc_items(await route(
        _doc_comment("a reply", cid=DOC_REPLY, quoted=None, parent=DOC_COMMENT), ctx))
    assert (item.field, item.old, item.new) == ("reply", None, "a reply")
    assert item.ref == f"{DOC_REPLY} on {DOC_SLUG}"
    (item,) = _doc_items(await route(_doc_comment(), ctx))
    assert (item.field, item.old, item.new) == ("mention", QUOTED, MENTION_BODY)
    # a mention in a reply is still a mention
    (item,) = _doc_items(await route(
        _doc_comment(MENTION_BODY, cid=DOC_REPLY, quoted=None, parent=DOC_COMMENT), ctx))
    assert (item.field, item.old) == ("mention", None)


async def test_document_comment_snippets_capped(store):
    _tickets(store)
    ev = _doc_comment("b" * (DESCRIPTION_SNIPPET + 50), quoted="q" * (DESCRIPTION_SNIPPET + 9))
    (item,) = _doc_items(await route(ev, _doc_ctx(store)))
    assert item.new == "b" * DESCRIPTION_SNIPPET and item.old == "q" * DESCRIPTION_SNIPPET


async def test_document_from_payload_skips_lookup(store):
    _tickets(store)
    docs = _Docs(exc=AssertionError("must not be called"))
    (item,) = _doc_items(await route(_embed(_doc_comment("x")), _doc_ctx(store, docs)))
    assert docs.calls == []
    assert (item.issue_id, item.document, item.ref) == (
        DOC_ISSUE, DOC_TITLE, f"{DOC_COMMENT} on {DOC_SLUG}")
    # a null issue on the embedded document is still the payload's document (R1)
    store.set_mode(OWNER, "delegated", 1)
    (item,) = _doc_items(await route(_embed(_doc_comment("x"), issue=None),
                                     _doc_ctx(store, docs)))
    assert docs.calls == [] and item.issue_id == OWNER


@pytest.mark.parametrize("drop", ["id", "title", "slugId", "issue"])
async def test_incomplete_embedded_document_uses_lookup(store, drop):
    _tickets(store)
    docs = _Docs()
    ev = _embed(_doc_comment("x"))
    ev["data"]["documentContent"]["document"].pop(drop)
    (item,) = _doc_items(await route(ev, _doc_ctx(store, docs)))
    assert docs.calls == [DOC_COMMENT] and item.document == DOC_TITLE


async def test_document_from_lookup(store):
    _tickets(store)
    docs = _Docs()
    (item,) = _doc_items(await route(_doc_comment("x"), _doc_ctx(store, docs)))
    assert docs.calls == [DOC_COMMENT] and item.document == DOC_TITLE


@pytest.mark.parametrize("docs", [_Docs(doc=None), _Docs(exc=RuntimeError("boom")), None])
async def test_document_unknown(store, docs):
    _tickets(store)
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_yes, app_user_handle=HANDLE,
                        document_of=docs)
    out = await route(_doc_comment(), ctx)
    assert out == [Ignore("document comment: document unknown")]
    assert store.pending_context(DOC_ISSUE) == []


async def test_document_comment_echo(store):
    _tickets(store)
    ev = _doc_comment()
    ev["data"]["userId"] = APP
    ev["data"]["user"]["id"] = APP
    ev["actor"]["id"] = APP
    assert await route(ev, _doc_ctx(store)) == [Ignore("echo")]


async def test_document_comment_denied_mention_no_ack(store):
    _tickets(store)
    out = await route(_doc_comment(), _doc_ctx(store, allowed=_no))
    assert out == [Ignore("denied actor")]
    assert store.pending_context(DOC_ISSUE) == []


async def test_document_mention_ack_one_target(store):
    _tickets(store)
    out = await route(_doc_comment(), _doc_ctx(store))
    assert _doc_replies(out) == [DocReply(CONTENT_ID, DOC_COMMENT, ONE)]
    assert isinstance(out[0], AddContext)  # context first, then the ack


async def test_document_mention_ack_in_reply_thread(store):
    _tickets(store)
    out = await route(_doc_comment(cid=DOC_REPLY, quoted=None, parent=DOC_COMMENT),
                      _doc_ctx(store))
    assert _doc_replies(out) == [DocReply(CONTENT_ID, DOC_COMMENT, ONE)]


async def test_document_mention_ack_two_targets(store):
    _tickets(store, issue=True, owner=True)
    out = await route(_doc_comment(), _doc_ctx(store))
    assert _doc_replies(out) == [DocReply(
        CONTENT_ID, DOC_COMMENT, "Noted. RET-1, RET-2 pick this up on its next turn.")]


async def test_document_mention_ack_identifier_falls_back_to_document(store):
    store.upsert_ticket(DOC_ISSUE)  # no identifier known yet
    store.set_mode(DOC_ISSUE, "delegated", 1)
    out = await route(_doc_comment(), _doc_ctx(store))
    assert _doc_replies(out) == [DocReply(CONTENT_ID, DOC_COMMENT, ONE)]


async def test_document_mention_ack_no_target(store):
    _tickets(store, issue=False)
    out = await route(_doc_comment(), _doc_ctx(store))
    assert out == [Ignore("document not routed"),
                   DocReply(CONTENT_ID, DOC_COMMENT, NONE_TEXT)]


async def test_document_comment_bot_is_context_without_ack(store):
    _tickets(store)
    ev = _doc_comment()
    ev["actor"]["type"] = "integration"
    out = await route(ev, _doc_ctx(store, allowed=_no))
    assert [i.field for i in _doc_items(out)] == ["mention"]
    assert _doc_replies(out) == []


async def test_project_comment_still_not_on_an_issue(store):
    ev = _doc_comment("plain words")
    del ev["data"]["documentContentId"]
    ev["data"]["projectUpdateId"] = "pu-1"
    assert await route(ev, _doc_ctx(store)) == [Ignore("comment not on an issue")]


# ------------------------------------------------- Document events (RET-344)

DOC_AT = "2026-12-16T18:00:00.000Z"
PROJECT_DOC = "f8398335-0000-4000-8000-0000000000f8"  # a project document (no issue)


def _doc_event(action="update", updated_from=None, *, doc_id=DOC_ID, issue=DOC_ISSUE,
               title=DOC_TITLE, actor=HUMAN, **data):
    """A ``Document`` data-change webhook built from spec §2 (no live payload seen yet)."""
    ev = {
        "action": action, "type": "Document", "createdAt": DOC_AT,
        "actor": {"id": actor, "name": "Mike", "type": "user"},
        "data": {"id": doc_id, "title": title, "issueId": issue, "projectId": None,
                 "slugId": DOC_SLUG, "creatorId": HUMAN, "trashed": None,
                 "archivedAt": None, "updatedAt": DOC_AT, **data},
        "url": f"https://linear.app/x/document/{DOC_SLUG}",
        "organizationId": "00000000-0000-4000-8000-0000000000aa",
        "webhookId": "00000000-0000-4000-8000-0000000000bb",
    }
    if updated_from is not None:
        ev["updatedFrom"] = updated_from
    return ev


def _doc_item(field, old=None, new=None, issue_id=DOC_ISSUE):
    return ContextItem(issue_id=issue_id, kind="document", field=field, old=old, new=new,
                       actor="Mike", at=DOC_AT, document=DOC_TITLE)


@pytest.mark.parametrize("key", ["content", "contentData"])
async def test_document_edit(ctx, store, key):
    _tickets(store)
    ev = _doc_event(updated_from={key: "old body", "updatedAt": "t0"})
    assert _items(await route(ev, ctx)) == (_doc_item("edited"),)


async def test_document_title_change(ctx, store):
    _tickets(store)
    ev = _doc_event(updated_from={"title": "Old name", "updatedAt": "t0"}, title="New name")
    (item,) = _items(await route(ev, ctx))
    assert (item.field, item.old, item.new, item.document) == (
        "title", "Old name", "New name", "New name")


@pytest.mark.parametrize("updated_from,data", [
    ({"trashed": False}, {"trashed": True}),
    ({"trashed": None}, {"trashed": True}),
    ({"archivedAt": None}, {"archivedAt": DOC_AT}),
    ({"trashed": False, "archivedAt": None}, {"trashed": True, "archivedAt": DOC_AT}),
])
async def test_document_trashed_is_deleted(ctx, store, updated_from, data):
    _tickets(store)
    ev = _doc_event(updated_from=updated_from, **data)
    assert _items(await route(ev, ctx)) == (_doc_item("deleted"),)


@pytest.mark.parametrize("updated_from,data", [
    ({"trashed": True}, {"trashed": False}),            # restored from the trash
    ({"archivedAt": DOC_AT}, {"archivedAt": None}),     # unarchived
])
async def test_document_restore_not_meaningful(ctx, store, updated_from, data):
    _tickets(store)
    ev = _doc_event(updated_from=updated_from, **data)
    assert await route(ev, ctx) == [Ignore("no meaningful document change")]


async def test_document_remove_is_deleted(ctx, store):
    _tickets(store)
    assert _items(await route(_doc_event("remove"), ctx)) == (_doc_item("deleted"),)


async def test_document_create_on_delegated_ticket(ctx, store):
    _tickets(store, record=False)
    (item,) = _items(await route(_doc_event("create"), ctx))
    assert item == _doc_item("new", new=DOC_TITLE)


async def test_document_edit_and_rename_together(ctx, store):
    _tickets(store)
    ev = _doc_event(updated_from={"content": "x", "title": "Old"})
    assert [(i.field, i.old) for i in _items(await route(ev, ctx))] == [
        ("edited", None), ("title", "Old")]


@pytest.mark.parametrize("updated_from", [
    {"sortOrder": 1.5},
    {"icon": "Book", "color": "#fff"},
    {"subDocumentSortOrder": 2, "updatedAt": "t0"},
    {"updatedAt": "t0"},
    {},
])
async def test_document_update_without_meaningful_change(ctx, store, updated_from):
    _tickets(store)
    ev = _doc_event(updated_from=updated_from)
    assert await route(ev, ctx) == [Ignore("no meaningful document change")]


async def test_document_event_echo(ctx, store):
    _tickets(store)
    ev = _doc_event(updated_from={"content": "x"}, actor=APP)
    assert await route(ev, ctx) == [Ignore("echo")]
    assert await route(_doc_event("create", actor=APP), ctx) == [Ignore("echo")]


async def test_document_event_denied_actor(store):
    _tickets(store)
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no, app_user_handle=HANDLE)
    out = await route(_doc_event(updated_from={"content": "x"}), ctx)
    assert out == [Ignore("denied actor")]


async def test_document_event_bot_actor_exempt(store):
    _tickets(store)
    ctx = RouterContext(store=store, app_user_id=APP, allowed=_no, app_user_handle=HANDLE)
    ev = _doc_event(updated_from={"content": "x"})
    ev["actor"]["type"] = "integration"
    assert [i.field for i in _items(await route(ev, ctx))] == ["edited"]


@pytest.mark.parametrize("issue,owner,record,doc_issue,expected", [
    (True, False, True, DOC_ISSUE, [DOC_ISSUE]),
    (False, True, True, DOC_ISSUE, [OWNER]),
    (True, True, True, DOC_ISSUE, [DOC_ISSUE, OWNER]),
    (False, True, True, None, [OWNER]),        # a project doc: its recorded owner
])
async def test_document_event_targets(ctx, store, issue, owner, record, doc_issue, expected):
    _tickets(store, issue=issue, owner=owner, record=record)
    ev = _doc_event(updated_from={"content": "x"}, issue=doc_issue)
    assert [i.issue_id for i in _items(await route(ev, ctx))] == expected


async def test_document_event_project_doc_by_payload_id(ctx, store):
    _tickets(store, issue=False, owner=True, record=False)
    store.record_document(OWNER, PROJECT_DOC)
    ev = _doc_event(updated_from={"content": "x"}, doc_id=PROJECT_DOC, issue=None)
    assert [i.issue_id for i in _items(await route(ev, ctx))] == [OWNER]
    # another document with no issue and no recorded owner routes nowhere
    other = _doc_event(updated_from={"content": "x"}, issue=None)
    store.set_mode(OWNER, "untouched", 1)
    assert await route(other, ctx) == [Ignore("document not routed")]


async def test_document_event_not_routed(ctx, store):
    _tickets(store, issue=False, owner=False)
    assert await route(_doc_event(updated_from={"content": "x"}), ctx) == [
        Ignore("document not routed")]


async def test_document_other_action_ignored(ctx, store):
    _tickets(store)
    assert await route(_doc_event("restore"), ctx) == [Ignore("document restore")]


async def test_document_edit_burst_one_digest_line(ctx, store):
    """Review Focus 2: human edit, app echo, human edit, human edit -> one Edited line."""
    _tickets(store)
    for actor in (HUMAN, APP, HUMAN, HUMAN):
        out = await route(_doc_event(updated_from={"content": "x"}, actor=actor), ctx)
        for d in out:
            if isinstance(d, AddContext):
                store.add_context(d.items)
    items = store.pending_context(DOC_ISSUE)
    assert len(items) == 3
    assert fold(items) == f'{HEADER}\n- [Document "{DOC_TITLE}"] Edited (Mike)'


async def test_first_document_event_logged_in_full_once(ctx, store, caplog):
    _tickets(store)
    with caplog.at_level(logging.INFO, logger="hermes_linear.router"):
        await route(_doc_event(updated_from={"content": "x"}), ctx)
        await route(_doc_event(updated_from={"title": "Old"}), ctx)
    msgs = [r.getMessage() for r in caplog.records if r.name == "hermes_linear.router"]
    full = [m for m in msgs if "payload=" in m]
    assert len(full) == 1 and '"type": "Document"' in full[0]
    assert full[0].startswith("linear: first document event; document " + DOC_ID)
    assert f"linear: document on document {DOC_ID} (update); targets ['{DOC_ISSUE}']" \
        in msgs
