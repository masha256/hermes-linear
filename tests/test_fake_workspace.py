"""The RET-163 additions to ``FakeWorkspace`` answer like ``LinearClient`` (shapes, errors)."""

from __future__ import annotations

import asyncio

import pytest

from fake_workspace import PROJECT, TEAM, FakeWorkspace

from hermes_linear.linear_client import LinearError


def run(coro):
    return asyncio.run(coro)


def test_documents_roundtrip():
    ws = FakeWorkspace()
    iid = ws.add_issue("RET-1", title="T")
    made = run(ws.document_create("Spec", "# s", issue_id=iid, project_id=None))
    assert run(ws.documents_on(issue_id="RET-1")) == [
        {"id": made["id"], "title": "Spec", "url": made["url"], "creator_id": "app-user"}]
    human = ws.add_document("Notes", issue=iid, creator="human-1")
    assert run(ws.documents_on(issue_id=iid))[-1]["creator_id"] == "human-1"
    del ws.documents[human]
    slug = ws.documents[made["id"]]["slugId"]
    got = run(ws.document_get(slug))
    assert got["issue"] == {"id": iid, "identifier": "RET-1", "title": "T"}
    assert got["project"] is None and got["creator"] == "Neo"
    assert run(ws.document_get("000000000000")) is None
    run(ws.document_update(made["id"], {"content": "new"}))
    assert ws.documents[made["id"]]["content"] == "new"
    with pytest.raises(AssertionError):
        run(ws.document_update(made["id"], {"trashed": True}))


def test_document_containers_parent_and_pages():
    """RET-310: every container kind, a page inheriting its parent's container, pages."""
    ws = FakeWorkspace()
    iid = ws.add_issue("RET-1", title="T")
    ws.cycles_rows[TEAM] = [{"id": "cy-1", "number": 3, "name": ""}]
    ws.add_release("rel-1", "1.0")
    on_issue = ws.add_document("I", issue=iid)
    on_team = ws.add_document("T", team=TEAM)
    on_cycle = ws.add_document("C", cycle="cy-1")
    on_release = ws.add_document("R", release="rel-1")
    on_project = ws.add_document("P", project=PROJECT["id"])
    expect = {on_issue: {"kind": "issue", "id": iid, "name": "RET-1"},
              on_team: {"kind": "team", "id": TEAM, "name": "RET"},
              on_cycle: {"kind": "cycle", "id": "cy-1", "name": "3"},
              on_release: {"kind": "release", "id": "rel-1", "name": "1.0"},
              on_project: {"kind": "project", "id": PROJECT["id"], "name": PROJECT["name"]}}
    for did, container in expect.items():
        got = run(ws.document_get(did))
        assert got["container"] == container
        assert got["slug_id"] == ws.documents[did]["slugId"]
        assert got["content_id"] == ws.documents[did]["contentId"]
        assert got["parent"] is None and got["pages"] == []
    page = run(ws.document_create("Child", "c", parent_id=on_project))
    got = run(ws.document_get(page["id"]))
    assert got["parent"] == {"id": on_project, "title": "P"}
    assert got["container"] == expect[on_project] and got["project"]["id"] == PROJECT["id"]
    assert run(ws.document_get(on_project))["pages"] == [{"id": page["id"], "title": "Child"}]
    assert [d["id"] for d in run(ws.documents_in("parent", on_project))] == [page["id"]]
    assert [d["id"] for d in run(ws.documents_in("team", TEAM))] == [on_team]
    assert [d["id"] for d in run(ws.documents_in("cycle", "cy-1"))] == [on_cycle]
    assert [d["id"] for d in run(ws.documents_in("release", "rel-1"))] == [on_release]
    assert [d["id"] for d in run(ws.documents_in("issue", "RET-1"))] == [on_issue]
    assert run(ws.documents_in("project", PROJECT["id"]))[0]["creator_id"] == "app-user"
    assert run(ws.releases()) == [{"id": "rel-1", "name": "1.0"}]


def test_document_create_needs_exactly_one_container():
    ws = FakeWorkspace()
    for kw in ({}, {"team_id": TEAM, "parent_id": "d"}, {"issue_id": None, "project_id": None}):
        with pytest.raises(ValueError):
            run(ws.document_create("T", "c", **kw))
    with pytest.raises(ValueError):
        run(ws.documents_in("initiative", "x"))
    made = run(ws.document_create("T", "c", team_id=TEAM))
    assert ("document_create", ("T", "c", None, None, {"team_id": TEAM})) in ws.writes()
    assert run(ws.document_get(made["id"]))["container"]["kind"] == "team"


def test_document_comments():
    ws = FakeWorkspace()
    iid = ws.add_issue("RET-1", title="T")
    did = ws.add_document("Spec", issue=iid)
    content = ws.documents[did]["contentId"]
    top = ws.add_document_comment(did, "@neo look", user="human-1")
    assert run(ws.comment_get(top)) == {"id": top, "issue_id": None, "parent_id": None,
                                        "resolved_at": None, "document_content_id": content}
    issue_comment = ws.add_comment(iid, "hi")
    assert run(ws.comment_get(issue_comment))["document_content_id"] is None
    doc = ws.documents[did]
    assert run(ws.comment_document(top)) == {
        "id": did, "title": "Spec", "url": doc["url"], "slug_id": doc["slugId"],
        "content_id": content, "issue_id": iid, "identifier": "RET-1"}
    assert run(ws.comment_document(issue_comment)) is None
    assert run(ws.comment_document("nope")) is None
    reply = run(ws.comment_create_on_document(content, "done", top))
    assert run(ws.comment_get(reply))["parent_id"] == top
    assert ("comment_create_on_document", (content, "done", top)) in ws.writes()
    for parent in (reply, issue_comment, "nope"):  # a reply, another thread, unknown
        with pytest.raises(LinearError) as ei:
            run(ws.comment_create_on_document(content, "x", parent))
        assert ei.value.code == "INPUT_ERROR"


def test_project_writes_show_in_detail():
    ws = FakeWorkspace()
    pid = PROJECT["id"]
    run(ws.project_update_create(pid, "first", None))
    run(ws.project_update_create(pid, "second", "atRisk"))
    m = run(ws.milestone_create(pid, "Beta", None, "2026-12-31"))
    run(ws.project_link_create(pid, "https://e.test/r", None))
    run(ws.project_link_create(pid, "https://e.test/r", "repo"))  # duplicates are accepted
    with pytest.raises(LinearError) as ei:
        run(ws.milestone_create(pid, "Beta", None, None))
    assert ei.value.code == "INPUT_ERROR"
    assert ei.value.detail == "A project milestone called 'Beta' already exists on this project."
    run(ws.milestone_update(m["id"], {"targetDate": None}))
    d = run(ws.project_detail(pid, 1))
    assert [u["body"] for u in d["updates"]] == ["second"] and d["health"] == "atRisk"
    assert d["milestones"] == [{"id": m["id"], "name": "Beta", "target_date": None}]
    assert [lk["label"] for lk in d["links"]] == ["Spec", "https://e.test/r", "repo"]
    assert run(ws.project_detail(pid, 0))["updates"] == []
    assert {c[0] for c in ws.writes()} == {
        "project_update_create", "milestone_create", "milestone_update", "project_link_create"}
