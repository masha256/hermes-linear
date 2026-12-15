# Workbench session presentation Implementation Plan

Linear: RET-308

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Neo's Linear agent sessions get a title, a plugin-derived superpowers checklist, the PR link, `continue` commentary, clean dismissal and stop handling, and selects that survive long options.

**Architecture:** A new `presentation.py` holds the pure builders (title text, plan entries from a ticket read) and the rebuild coroutine. Triggers live where the events already arrive: the router for titles, dismissal and PR webhooks; `Outbound.tool_event` for the skill load and sync/attach results; `Outbound.send` for commentary. Every Linear write goes through the existing per-session write queue or the ack writer, and any failure is logged and swallowed.

**Tech Stack:** Python 3.11+, asyncio, sqlite3 store, pytest (+ pytest-asyncio), Hermes plugin public API only.

**Spec:** `docs/superpowers/specs/2026-12-14-workbench-session-presentation-design.md`

## Global Constraints

- Public Hermes plugin API only (`hermes_cli/data/plugin_api.json`); no Hermes core changes. `hermes plugins validate .` must keep passing with no new private imports.
- A presentation write (title, plan, link) never fails a tool call or a turn. Failures log one WARNING with the session id and the error type, never content.
- Title text: `f"{identifier} · {title}"`. Whitespace runs collapse to one space. Max 255 characters; when cut, the last character is `…`.
- Plan: at most 100 entries. Statuses `pending|inProgress|completed|canceled` only. At most 95 task entries, plus `… N more tasks` (pending) when cut. Content is capped at 10,000 characters.
- PR label: `"Pull request"`, via `addedExternalUrls`. PR URL test: `tools_attach.GITHUB_PR_RE`.
- Task tickets match `sync.MANAGED_TITLE_RE` (`^T\d+ ·`). Spec/Plan documents count only when their title starts with `Spec:` / `Plan:` AND their creator is the app user.
- `OPTION_VALUE_MAX = 256` (Linear's select option value limit).
- Commentary activity: `type: response`, `signal: "continue"`. It is never recorded in `Outbound.responded`.
- Dismissed sessions get no "Stopped." response.
- Tests: `.venv/bin/pytest -q` in `.worktrees/ret308`. Baseline: 1877 passed. Edit with `write_file`/`patch` only (no heredocs, `python -c` or `sed -i`).
- Commit messages end with `(RET-308 T<n>)`.

## Review Focus

1. A Linear read that returns an issue with no children, documents or attachments (a fresh ticket): the plan must be Design inProgress plus pending rows, not an exception. The test goes in Task 2.
2. A session marked superpowers whose ticket was un-delegated, then re-delegated (new session): the new session is NOT marked until its own skill load, and the old mark doesn't suppress the new session's todo plan. The test goes in Task 4.
3. Commentary arriving while a select is pending, then the select is answered: no commentary is lost silently without a log, and none is posted while the select shows. The test goes in Task 6.
4. A dismissal event for a session the store has never seen (a restart, or another profile): no exception and no post, only the WARNING log. The test goes in Task 7.
5. A clarify whose choices are all short but one: the whole set is numbered, and a typed free-text answer (not a select value) passes through unchanged. The test goes in Task 1.

---

### Task 1: Select options over 256 characters — RET-312

**Files:**
- Modify: `hermes_linear/renderer.py` (two helpers)
- Modify: `hermes_linear/outbound.py:512-524` (`_elicit`)
- Modify: `hermes_linear/sessions_open.py:245-297` (`resolve_control`, `answer_pending`: map the answer)
- Test: `tests/test_renderer.py`, `tests/test_pending_questions.py`, `tests/test_adapter_outbound.py`

**Interfaces:**
- Produces: `renderer.OPTION_VALUE_MAX = 256`; `renderer.select_values(choices: Sequence[str]) -> list[str]` returns the choices unchanged when all are at most 256, else `f"{i}. {c}"` (1-based), each cut to 256 with `…`; `renderer.full_choice(answer: str, choices: Sequence[str]) -> str` maps a value equal to one of `select_values(choices)` back to its choice, otherwise returns `answer` unchanged.

- [ ] **Step 1: Write the failing tests**

```python
def test_select_values_short_set_unchanged():
    assert renderer.select_values(["a", "b"]) == ["a", "b"]

def test_select_values_numbers_whole_set_when_one_is_long():
    vals = renderer.select_values(["x" * 300, "short"])
    assert vals[1] == "2. short"
    assert vals[0].startswith("1. xxx") and len(vals[0]) == 256 and vals[0].endswith("…")

def test_full_choice_maps_back_and_passes_free_text():
    choices = ["x" * 300, "short"]
    vals = renderer.select_values(choices)
    assert renderer.full_choice(vals[0], choices) == choices[0]
    assert renderer.full_choice("something typed", choices) == "something typed"
```

In `test_adapter_outbound.py`, add `test_clarify_long_choices_posts_numbered_select`: a clarify with choices `["x"*300, "b"]` posts one elicitation. Its `signalMetadata.options` values all have `len <= 256`, its body ends with a numbered list containing the full 300-char choice, and the stored control row keeps the full choices. Then `test_clarify_long_choice_answer_resolves_full_choice` (live row: `_resolve_clarify` receives the full choice) and `test_pending_long_choice_answer_turn_text` in `test_pending_questions.py` (the answer turn body is `Answer to "<q>": <full choice>`).

- [ ] **Step 2: Run them, expect failures** (`AttributeError: select_values`, then wrong option values).
- [ ] **Step 3: Implement.** `_elicit` for clarify builds `options = [{"label": v, "value": v} for v in select_values(choices)]`. When the values differ from the choices, it appends `"\n\n" + "\n".join(f"{i}. {c}" for i, c in enumerate(choices, 1))` to the body. The re-post path calls `_elicit` with the same row, so it inherits this. `resolve_control` and `answer_pending` apply `full_choice(d.answer, row.choices)` for clarify rows before using the answer.
- [ ] **Step 4: Run the full suite.** Expected: all pass.
- [ ] **Step 5: Commit** `Select options over 256 chars: numbered values, full choices in body (RET-308 T1)`.

### Task 2: Client `summary` + presentation builders — RET-313

**Files:**
- Modify: `hermes_linear/linear_client.py` (`update_session` gains `summary`; new `QUERY_PRESENTATION` + `presentation_snapshot`)
- Create: `hermes_linear/presentation.py`
- Test: `tests/test_presentation.py` (new), `tests/test_linear_client.py`

**Interfaces:**
- Produces:
  - `LinearClient.update_session(sid, *, plan=None, external_urls=None, added_external_urls=None, summary: str | None = None)`. `summary` is sent only when it is not None.
  - `LinearClient.presentation_snapshot(issue_id: str) -> dict` returns `{"documents": [{"title", "creator_id"}], "children": [{"title", "state_type", "labels": [str]}], "attachments": [str url]}`. It reads `issue(id){ documents{nodes{title creator{id}}} children(first:250){nodes{title state{type} labels{nodes{name}}}} attachments{nodes{url}} }`.
  - `presentation.session_title(identifier: str, title: str | None) -> str | None` (None when the title is empty or blank).
  - `presentation.build_plan(snap: dict, app_user_id: str) -> list[dict]` (the §1.4 table).

- [ ] **Step 1: Failing tests** in `tests/test_presentation.py`:
  - `test_title_format_and_whitespace`: `session_title("RET-1", "a\n  b") == "RET-1 · a b"`.
  - `test_title_cut_to_255_with_ellipsis`: `len == 255` and it ends with `…`.
  - `test_title_none_without_title`.
  - `test_plan_fresh_ticket`: an empty snapshot gives `[Design inProgress, Spec pending, Plan pending, Pull request pending]`.
  - `test_plan_spec_only`: Design completed, Spec inProgress.
  - `test_plan_spec_and_plan_no_task_started`: Spec completed, Plan inProgress, tasks pending.
  - `test_plan_task_states_map`: backlog/unstarted/triage → pending, started → inProgress, completed → completed, canceled → canceled; Plan completed.
  - `test_plan_blocked_label_suffix`: `"T2 · x (blocked)"`.
  - `test_plan_tasks_sorted_by_number`: `T10` comes after `T2`.
  - `test_plan_human_documents_ignored`: a `Spec:` document with a different creator → Design inProgress.
  - `test_plan_pr_states`: a PR attachment → completed; all tasks done and no PR → inProgress; else pending; a non-PR attachment is ignored.
  - `test_plan_cut_at_95_tasks`: 120 tasks → `len(plan) == 100`, `plan[-2]["content"] == "… 25 more tasks"`, and every status is in the allowed set.
  - In `test_linear_client.py`: `update_session(summary="t")` sends `input == {"summary": "t"}`, and `presentation_snapshot` parses a fake response into the shape above.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement** the builders as pure functions (no I/O) and the client method, copying the query style of `QUERY_ISSUE_SNAPSHOT`.
- [ ] **Step 4: Suite green.**
- [ ] **Step 5: Commit** `Presentation builders and session summary/snapshot client calls (RET-308 T2)`.

### Task 3: Session title on delegation sessions — RET-314

**Files:**
- Modify: `hermes_linear/models.py` (new `SetTitle`)
- Modify: `hermes_linear/router.py:234-244` (delegation `created` path)
- Modify: `hermes_linear/adapter.py` (decision handler)
- Modify: `hermes_linear/sessions_open.py` (~line 218, a newly created session)
- Test: `tests/test_router_agent.py`, `tests/test_adapter_inbound.py`, `tests/test_pending_questions.py` (or the sessions_open test that covers creation)

**Interfaces:**
- Consumes: `presentation.session_title`, `LinearClient.update_session(summary=)`.
- Produces: `models.SetTitle(agent_session_id: str, text: str)` (frozen dataclass).

- [ ] **Step 1: Failing tests:**
  - `test_delegation_created_emits_set_title`: the decisions end with `SetTitle(sid, "RET-9 · Fix it")`, using the webhook's `agentSession.issue.identifier/title`.
  - `test_mention_created_no_set_title`, `test_prompted_no_set_title`, `test_declined_task_ticket_no_set_title`, `test_created_without_issue_title_no_set_title`.
  - Adapter: `test_set_title_written_after_ack`: the fake client sees `update_session(sid, summary=…)` after the ack activity. `test_set_title_failure_logged_turn_runs`: the client raises, a WARNING is logged, and the turn still starts.
  - sessions_open: a newly created session on a delegated ticket gets the title once; a reused session gets no `summary` write.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** The router appends `SetTitle` only on the delegation `created` branch. The adapter queues the write on the ack writer (spawned, never awaited by the turn) and catches everything. `sessions_open` writes the title only in the branch that calls `create_session_on_issue`.
- [ ] **Step 4: Suite green.**
- [ ] **Step 5: Commit** `Title delegation sessions "<ID> · <title>" once (RET-308 T3)`.

### Task 4: Superpowers mark and plan rebuild — RET-315

**Files:**
- Modify: `hermes_linear/store.py` (table `superpowers_sessions`; `mark_superpowers(sid, issue_id)`, `is_superpowers(sid) -> bool`, `newest_delegation_session(issue_id) -> SessionRow | None`)
- Modify: `hermes_linear/presentation.py` (`PlanRebuilder`)
- Modify: `hermes_linear/outbound.py:728-774` (`tool_event` triggers, todo suppression)
- Modify: `hermes_linear/adapter.py` (construct the rebuilder)
- Test: `tests/test_store.py`, `tests/test_presentation.py`, `tests/test_adapter_outbound.py`

**Interfaces:**
- Consumes: `LinearClient.presentation_snapshot`, `presentation.build_plan`, `ActivityWriter.update_plan`.
- Produces:
  - `presentation.PlanRebuilder(adapter)` with `request(sid: str, issue_id: str) -> None`. It is synchronous and on the loop. It submits at most one pending rebuild per sid onto `outbound.writes`; the queued factory reads the snapshot at run time and writes the plan; any exception → WARNING, returns True.
  - `Outbound.rebuild_plan(t: Target) -> None`: requests a rebuild for `t.sid`, plus for `store.newest_delegation_session(issue)` when that is a different sid and `is_superpowers`.
  - `REBUILD_TOOLS = frozenset({"linear_sync_spec", "linear_sync_plan", "linear_task_state"})`; `SKILL_NAME_SUFFIX = "manage-superpowers"`.

- [ ] **Step 1: Failing tests:**
  - Store: a mark round-trips across a store reopen; `newest_delegation_session` picks the newest `kind == "delegation"` row.
  - `test_skill_view_marks_and_rebuilds`: a finish event for `skill_view` with `args={"name": "linear:manage-superpowers"}` and a non-error result marks the session and writes one plan built from the fake snapshot.
  - `test_skill_view_other_skill_ignored`.
  - `test_sync_tools_rebuild_only_on_ok`: an `{"ok": true}` result rebuilds; `{"ok": false}` doesn't.
  - `test_todo_suppressed_for_superpowers_session`: after the mark, a todo finish event writes no plan; an unmarked session still gets the todo plan.
  - `test_rebuild_coalesces`: three requests before the queue drains → one snapshot read.
  - `test_rebuild_also_targets_delegation_session`: a sync in a mention-thread turn rebuilds both sessions when the delegation session is marked.
  - `test_rebuild_failure_logged`: the snapshot raises → WARNING, no plan write, no exception.
  - Review Focus 2: `test_new_delegation_session_not_marked_by_old`.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** In `tool_event` phase `finish`: run the skill and REBUILD_TOOLS checks before the existing todo branch. Parse the result JSON for `ok` with `json.loads` guarded by try/except. `skill_view` counts when the result is not an error status. The issue id comes from `store.session(t.sid).issue_id`.
- [ ] **Step 4: Suite green.**
- [ ] **Step 5: Commit** `Superpowers sessions: plugin-derived plan, todo plan suppressed (RET-308 T4)`.

### Task 5: PR link on the session — RET-316

**Files:**
- Modify: `hermes_linear/tools_attach.py` (`_attach` URL branch)
- Modify: `hermes_linear/router.py:593-607` (`_attachment`) and `hermes_linear/models.py` (new `LinkPR`)
- Modify: `hermes_linear/adapter.py` (the `LinkPR` handler)
- Test: `tests/test_tools_attach.py`, `tests/test_router_context.py` (or wherever `_attachment` is tested), `tests/test_adapter_inbound.py`

**Interfaces:**
- Consumes: `Outbound.rebuild_plan`, `PlanRebuilder.request`, `store.newest_delegation_session`, `store.is_superpowers`.
- Produces: `models.LinkPR(issue_id: str, url: str)`.

- [ ] **Step 1: Failing tests:**
  - attach: a PR URL attached in a Linear session → `update_session(turn_sid, added_external_urls=[{"label": "Pull request", "url": u}])` and a rebuild request. `ALREADY_LINKED` still links. A non-PR URL doesn't link. A failing link write still returns `ok: true` (or the ALREADY_LINKED error as before) and logs a WARNING. Outside a Linear session there is no link write.
  - router: an attachment `create` with a PR URL on a delegated ticket → `[AddContext(...), LinkPR(issue_id, url)]`. `update` or a non-PR URL → no `LinkPR`. A denied actor → neither.
  - adapter: `LinkPR` → the newest delegation session gets the link; a superpowers session also gets a rebuild; with no delegation session, nothing happens and nothing raises.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** In `_attach`, after the attachment write (success or ALREADY_LINKED), when `ctx.is_linear` and the turn is found (same lookup as `_session_link`): call `ctx.client.update_session`, catch everything, then hop to the loop to request the rebuild (the handler already runs on the loop; check `agent_tools._tool`'s threading before choosing).
- [ ] **Step 4: Suite green.**
- [ ] **Step 5: Commit** `PR link added to the session on attach and on PR attachment webhooks (RET-308 T5)`.

### Task 6: `continue` on agent commentary — RET-317

**Files:**
- Modify: `hermes_linear/outbound.py:302-374` (`_classify`/`send`), `:250-253` (`_suppressed`)
- Test: `tests/test_adapter_outbound.py`, `tests/test_elicitation_visibility.py`

**Interfaces:**
- Produces: a new send kind `"commentary"` inside `Outbound` (internal).

- [ ] **Step 0: Verify the discriminator against the installed Hermes** (spec §9). Write a scratch probe `$TMPDIR/ret308_probe_commentary.py`, run with the Hermes venv from `~/.hermes/hermes-agent` (`PYTHONPATH=. venv/bin/python …`). It drives `gateway/run_turn_runner.py`'s `interim_assistant_cb` path for a non-editing adapter whose `send` records `(content, reply_to, metadata)`, plus `_run_agent_inactivity_warning`. Record in the report: commentary metadata has `reply_to_message_id` and the stuck warning's doesn't. If both carry it, STOP and report BLOCKED with the two metadata dicts. Don't pick another discriminator.
- [ ] **Step 1: Failing tests:**
  - `test_commentary_posts_continue_response`: a send with `{"reply_to_message_id": mid, "_interim_send": True}` → one activity `type == "response"`, `signal == "continue"`, and `mid not in outbound.responded`. The later final is a plain response.
  - `test_status_notice_stays_thought`: an `_interim_send` send with no `reply_to_message_id` → an ephemeral-or-plain thought, as today.
  - `test_commentary_held_while_select_pending` (Review Focus 3): no activity posted while the control is live, and a DEBUG log line.
  - `test_commentary_after_final_dropped`.
  - `test_fallback_after_dedup_is_plain_response`: commentary, then a SUCCESS outcome with no final → the last activity is a response without a signal, with the commentary text.
  - Update `test_interim_send_is_thought` (and any test pinning commentary as a thought) to the new behaviour. Name each changed test in the commit body.
- [ ] **Step 2: Run, expect failures.**
- [ ] **Step 3: Implement.** In `send`, a `thought` with `target.via == "reply_to_message_id"` becomes `commentary`. It keeps the I1 drop rule and `last_thought.put`, then posts `renderer.response(body)` via `_post(..., signal="continue")`. `_suppressed` also covers `content.get("type") == "response"` when the call carries `signal == "continue"`: pass a flag, don't inspect kwargs loosely.
- [ ] **Step 4: Suite green.**
- [ ] **Step 5: Commit** `Agent commentary posts as continue responses (RET-308 T6)`.

### Task 7: Dismissal, un-delegation and stop paths — RET-318

**Files:**
- Modify: `hermes_linear/models.py` (`Interrupt` gains `dismissed: bool = False`, `only_if_busy: bool = False`)
- Modify: `hermes_linear/router.py:168-171` (other actions, `dismissedAt`), `:526-530` (un-delegation)
- Modify: `hermes_linear/turns.py:409-436` (`interrupt(sid, *, dismissed=False)`, new `has_work(sid) -> bool`)
- Modify: `hermes_linear/outbound.py:413-418` (`_answer_stopped` honours `dismissed`)
- Modify: `hermes_linear/adapter.py:527-530`
- Test: `tests/test_router_agent.py`, `tests/test_adapter_inbound.py`, new `tests/test_stop_paths.py`

**Interfaces:**
- Produces: `TurnEngine.has_work(sid) -> bool` (in flight or queued); `Outbound.dismissed` (a `_Bounded` of sids).

- [ ] **Step 1: Failing tests:**
  - router: action `"updated"` (or any other) → `[Interrupt(sid, dismissed=True)]` plus a WARNING naming the action and the sorted keys, with no body text in the log. `created`/`prompted` whose session has `dismissedAt` → the same Interrupt and no StartTurn. Un-delegation → `Interrupt(s, only_if_busy=True)` for each session.
  - adapter: `only_if_busy` with an idle session → no "Stopped." and no activity. Review Focus 4: a dismissal for an unknown sid → no exception, no post.
  - `tests/test_stop_paths.py`: the eight paths of spec §5.3, each asserting exactly one non-continue response (or none for dismissal) and no activity after it. Reuse the env fixtures of `test_adapter_outbound.py` (`new_adapter`, `settle`, `FakeSleep`).
- [ ] **Step 2: Run, expect failures** (only the new behaviour; existing paths 1–7 may already pass, and that is fine: they pin today's behaviour).
- [ ] **Step 3: Implement.** For a dismissed session, the adapter drops pending questions, adds the sid to `outbound.dismissed`, and calls `turns.interrupt(sid, dismissed=True)`, which skips the idle-path "Stopped." post. `_answer_stopped` marks the turn responded but posts nothing when the sid is in `dismissed`. With `only_if_busy`, the adapter skips the Interrupt entirely when `not turns.has_work(sid)`.
- [ ] **Step 4: Suite green.**
- [ ] **Step 5: Commit** `Dismissal stops without a reply; un-delegation stops only busy sessions; stop-path tests (RET-308 T7)`.

### Task 8: Docs — RET-319

**Files:**
- Modify: `README.md` (behaviour table rows: title, plan, PR link, commentary, dismissal, long options)
- Modify: `docs/superpowers/specs/2026-12-14-workbench-session-presentation-design.md` (§9: record the T6 Step 0 result)

- [ ] **Step 1:** grep `tests/*.py` for `README.md` to find the strings tests pin, and keep them.
- [ ] **Step 2:** Add the rows: one or two sentences each, human prose (Mike's README rule: no reference dump), each sentence checked against the code from Tasks 1–7.
- [ ] **Step 3:** Suite and `hermes plugins validate .` green.
- [ ] **Step 4: Commit** `README: session presentation behaviour (RET-308 T8)`.
