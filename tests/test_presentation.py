"""Tests for hermes_linear.presentation: the pure session title and plan builders (RET-308)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from hermes_linear.presentation import PlanRebuilder, build_plan, session_title

APP = "app-user-1"
STATUSES = {"pending", "inProgress", "completed", "canceled"}
PR_URL = "https://github.com/acme/repo/pull/42"


def _snap(*, spec=False, plan=False, children=(), attachments=(), docs=()):
    documents = list(docs)
    if spec:
        documents.append({"title": "Spec: Design", "creator_id": APP})
    if plan:
        documents.append({"title": "Plan: Build", "creator_id": APP})
    return {"documents": documents, "children": list(children), "attachments": list(attachments)}


def _task(n, state="unstarted", name="x", labels=()):
    return {"title": f"T{n} · {name}", "state_type": state, "labels": list(labels)}


def _pairs(plan):
    return [(e["content"], e["status"]) for e in plan]


# -- title ---------------------------------------------------------------


def test_title_format_and_whitespace():
    assert session_title("RET-1", "a\n  b") == "RET-1 · a b"


def test_title_cut_to_255_with_ellipsis():
    t = session_title("RET-1", "w" * 400)
    assert t is not None
    assert len(t) == 255
    assert t.endswith("…")
    assert t.startswith("RET-1 · www")


def test_title_exactly_255_is_not_cut():
    t = session_title("RET-1", "w" * (255 - len("RET-1 · ")))
    assert t is not None and len(t) == 255 and not t.endswith("…")


def test_title_none_without_title():
    assert session_title("RET-1", None) is None
    assert session_title("RET-1", "") is None
    assert session_title("RET-1", "  \n\t ") is None


# -- plan ----------------------------------------------------------------


def test_plan_fresh_ticket():
    assert _pairs(build_plan(_snap(), APP)) == [
        ("Design", "inProgress"), ("Spec", "pending"), ("Plan", "pending"),
        ("Pull request", "pending"),
    ]


def test_plan_spec_only():
    assert _pairs(build_plan(_snap(spec=True), APP)) == [
        ("Design", "completed"), ("Spec", "inProgress"), ("Plan", "pending"),
        ("Pull request", "pending"),
    ]


def test_plan_spec_and_plan_no_task_started():
    snap = _snap(spec=True, plan=True, children=[_task(1, "backlog"), _task(2, "unstarted")])
    assert _pairs(build_plan(snap, APP)) == [
        ("Design", "completed"), ("Spec", "completed"), ("Plan", "inProgress"),
        ("T1 · x", "pending"), ("T2 · x", "pending"), ("Pull request", "pending"),
    ]


def test_plan_task_states_map():
    snap = _snap(spec=True, plan=True, children=[
        _task(1, "backlog"), _task(2, "unstarted"), _task(3, "triage"),
        _task(4, "started"), _task(5, "completed"), _task(6, "canceled"),
    ])
    assert _pairs(build_plan(snap, APP)) == [
        ("Design", "completed"), ("Spec", "completed"), ("Plan", "completed"),
        ("T1 · x", "pending"), ("T2 · x", "pending"), ("T3 · x", "pending"),
        ("T4 · x", "inProgress"), ("T5 · x", "completed"), ("T6 · x", "canceled"),
        ("Pull request", "pending"),
    ]


def test_plan_completed_once_any_task_done_or_canceled():
    for state in ("completed", "canceled"):
        snap = _snap(spec=True, plan=True, children=[_task(1, state), _task(2)])
        assert _pairs(build_plan(snap, APP))[2] == ("Plan", "completed")
    # The rule reads the tasks only: a started task completes Plan even with no Plan doc.
    assert _pairs(build_plan(_snap(children=[_task(1, "started")]), APP))[2] == (
        "Plan", "completed")


def test_plan_blocked_label_suffix():
    snap = _snap(spec=True, plan=True, children=[
        _task(1, "started"), _task(2, "started", labels=["bug", "Blocked"]),
        _task(3, labels=["blockers"]),  # not the Blocked label
    ])
    contents = [e["content"] for e in build_plan(snap, APP)]
    assert contents[3:6] == ["T1 · x", "T2 · x (blocked)", "T3 · x"]


def test_plan_blocked_label_case_insensitive():
    # Same lookup as linear_task_state (case-insensitive): a team label `blocked` counts.
    snap = _snap(spec=True, plan=True, children=[
        _task(1, labels=["blocked"]), _task(2, labels=["BLOCKED"]), _task(3, labels=["Blocked"]),
    ])
    contents = [e["content"] for e in build_plan(snap, APP)]
    assert contents[3:6] == ["T1 · x (blocked)", "T2 · x (blocked)", "T3 · x (blocked)"]


def test_plan_tasks_sorted_by_number():
    snap = _snap(spec=True, plan=True, children=[_task(10), _task(2), _task(1)])
    contents = [e["content"] for e in build_plan(snap, APP)]
    assert contents[3:6] == ["T1 · x", "T2 · x", "T10 · x"]


def test_plan_non_task_children_ignored():
    snap = _snap(spec=True, plan=True, children=[
        {"title": "Sub-project A", "state_type": "started", "labels": []},
        {"title": "T1 without separator", "state_type": "started", "labels": []},
    ])
    assert _pairs(build_plan(snap, APP)) == [
        ("Design", "completed"), ("Spec", "completed"), ("Plan", "inProgress"),
        ("Pull request", "pending"),
    ]


def test_plan_human_documents_ignored():
    snap = _snap(docs=[{"title": "Spec: by a human", "creator_id": "human-1"},
                       {"title": "Plan: by a human", "creator_id": "human-1"},
                       {"title": "Notes", "creator_id": APP}])
    assert _pairs(build_plan(snap, APP))[:3] == [
        ("Design", "inProgress"), ("Spec", "pending"), ("Plan", "pending"),
    ]


def test_plan_pr_states():
    done = [_task(1, "completed"), _task(2, "canceled")]
    pr = lambda snap: _pairs(build_plan(snap, APP))[-1]  # noqa: E731
    # A PR attachment completes it, whatever the tasks say.
    assert pr(_snap(spec=True, plan=True, children=[_task(1, "started")],
                    attachments=[PR_URL])) == ("Pull request", "completed")
    assert pr(_snap(attachments=[PR_URL])) == ("Pull request", "completed")
    # All tasks completed or canceled and no PR: in progress.
    assert pr(_snap(spec=True, plan=True, children=done)) == ("Pull request", "inProgress")
    # A non-PR attachment is ignored.
    assert pr(_snap(spec=True, plan=True, children=done,
                    attachments=["https://example.com/x"])) == ("Pull request", "inProgress")
    assert pr(_snap(attachments=["https://github.com/acme/repo/issues/3"])) == (
        "Pull request", "pending")
    # Some task still open, or no tasks at all: pending.
    assert pr(_snap(spec=True, plan=True, children=[*done, _task(3, "started")])) == (
        "Pull request", "pending")
    assert pr(_snap(spec=True, plan=True)) == ("Pull request", "pending")


def test_plan_cut_at_95_tasks():
    snap = _snap(spec=True, plan=True,
                 children=[_task(n, "started") for n in range(120, 0, -1)])
    plan = build_plan(snap, APP)
    assert len(plan) == 100
    assert plan[3]["content"] == "T1 · x" and plan[97]["content"] == "T95 · x"
    assert plan[-2] == {"content": "… 25 more tasks", "status": "pending"}
    assert plan[-1]["content"] == "Pull request"
    assert all(e["status"] in STATUSES for e in plan)


def test_plan_content_capped_at_10000():
    snap = _snap(spec=True, plan=True,
                 children=[_task(1, name="n" * 20_000, labels=["Blocked"])])
    plan = build_plan(snap, APP)
    assert len(plan[3]["content"]) == 10_000
    assert all(len(e["content"]) <= 10_000 for e in plan)


def test_plan_entries_have_only_content_and_status():
    for e in build_plan(_snap(children=[_task(1)]), APP):
        assert set(e) == {"content", "status"}


# -- PlanRebuilder (§1.2, §1.5) -------------------------------------------


class _Client:
    def __init__(self):
        self.reads: list[str] = []
        self.gate: asyncio.Event | None = None

    async def presentation_snapshot(self, issue_id):
        self.reads.append(issue_id)
        if self.gate is not None:
            await self.gate.wait()
        return _snap(spec=True)


class _Writer:
    def __init__(self):
        self.plans: list[tuple] = []

    async def update_plan(self, sid, plan, **kw):
        self.plans.append((sid, plan))
        return True


def _rebuilder():
    from hermes_linear.outbound import _SessionWrites
    tasks: list = []
    a = SimpleNamespace(_client=_Client(), _activity_writer=_Writer(),
                        _router_ctx=SimpleNamespace(app_user_id=APP))
    a.outbound = SimpleNamespace(writes=_SessionWrites(
        lambda coro: tasks.append(asyncio.ensure_future(coro)) or tasks[-1]))
    return PlanRebuilder(a), a, tasks


async def _drain(tasks):
    for _ in range(5):
        await asyncio.sleep(0)
    await asyncio.gather(*tasks)


async def test_rebuilder_request_while_running_queues_one_more():
    rb, a, tasks = _rebuilder()
    a._client.gate = asyncio.Event()
    rb.request("S", "I")
    await asyncio.sleep(0)
    await asyncio.sleep(0)  # the factory runs: the pending flag is cleared
    assert a._client.reads == ["I"]
    rb.request("S", "I")
    rb.request("S", "I")  # absorbed by the one queued behind the running read
    a._client.gate.set()
    await _drain(tasks)
    assert a._client.reads == ["I", "I"]
    assert a._activity_writer.plans == [("S", build_plan(_snap(spec=True), APP))] * 2


async def test_rebuilder_pending_released_when_queue_drops_it():
    rb, a, tasks = _rebuilder()
    rb.request("S", "I")
    a.outbound.writes.reset()  # disconnect before the write ran
    await _drain(tasks)
    rb.request("S", "I")  # not absorbed by a write that will never run
    await _drain(tasks)
    assert a._client.reads == ["I"]


async def test_rebuilder_noop_without_client():
    rb, a, tasks = _rebuilder()
    a._client = None
    rb.request("S", "I")
    await _drain(tasks)
    assert a._activity_writer.plans == []
