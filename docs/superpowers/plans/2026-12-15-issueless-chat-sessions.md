# Agent sessions with no issue (Workbench chats) Implementation Plan

Linear: RET-309

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Answer Linear agent sessions that have no issue, as one Hermes session per chat. Show each turn the chat's newly attached issues and projects, and make every Linear write in a chat ask first.

**Architecture:** The router turns an issueless session event into a `StartTurn` with `issue_id=None` and `chat_id=chat:<sid>`. The store records it as a `chat` session with NULL issue. Every ticket-only reader skips such sessions. At hand-off the turn engine reads `agentSession.context`, prepends the not-yet-shown entries and marks them once the turn is admitted. Tools see `ToolContext.chat` and reuse RET-148's "no tree" gate logic, while keeping Linear's setting, select and approval keys.

**Tech Stack:** Python 3.11+, asyncio, sqlite3, pytest (the repo's fakes in `tests/fake_linear.py`, `tests/fake_workspace.py`).

**Spec:** `docs/superpowers/specs/2026-12-15-issueless-chat-sessions-design.md`

## Global Constraints

- Public Hermes plugin API only; no Hermes core changes (`hermes plugins validate .` must keep passing with no new private imports).
- Nothing changes for sessions that have an issue: the existing suite (2042 passed at base `9d0c120`'s parent `db6e2f0`) must stay green.
- Chat key: `chat_id = "chat:" + agentSessionId`, `thread_id = None`.
- Turn header for a chat: `[Linear chat · session <sid> · <author>]`.
- Store: `sessions.kind` accepts `chat`. `sessions.issue_id` becomes nullable, and `NULL` is allowed only with kind `chat`. `SCHEMA_VERSION` goes from 1 to 2.
- Chat context limits: 10 s query timeout, 20 new entries per turn, 2,000 characters per raw entry (cut with `…`). The created-payload and first-context INFO lines are capped at 20,000 characters.
- Ticket-only refusal: `{"ok": false, "error": "NOT_LINEAR_SESSION", "message": "This Linear chat has no ticket; this tool works only in a ticket's session."}`.
- Edit with `write_file`/`patch` only, never shell heredocs, `python -c` or `sed -i`. Run tests with `.venv/bin/pytest -q` in `.worktrees/ret309`.
- Every commit message ends with this task's sub-ticket ID, e.g. `(RET-4xx)`. The dispatch names it.

## Review Focus

1. A `prompted` event for a chat whose `created` predates the deploy (no store row) must still route as a chat, not crash on `issue_id=None` (Task 2 test `test_prompted_unknown_chat_routes_as_chat`).
2. An existing database with every session kind and pending controls must migrate with no row loss, and a second open must be a no-op (Task 1 test `test_migration_v1_to_v2_keeps_rows`).
3. A pending question or approval in a chat must not try to add the `Blocked` label to anything (Task 3 test `test_blocked_label_skipped_for_chat`).
4. `context` that isn't a list, or entries with neither issue nor project ids, must never fail the turn (Task 4 tests `test_context_not_a_list` and `test_unknown_entry_raw_json_capped`).
5. In a chat, an approved re-call must write exactly the approved targets and record nothing in `created_issues` / `created_documents` (Task 5 test `test_chat_approved_create_records_nothing`).

---

### Task 1: Store — `chat` sessions, nullable issue, `chat_context` — RET-330

**Files:**
- Modify: `hermes_linear/store.py` (`_SCHEMA` sessions table, `SCHEMA_VERSION`, `Store.__init__` migration, `SessionRow`, `record_session`, new `chat_context` methods)
- Test: `tests/test_store.py`

**Interfaces:**
- Produces: `SessionRow.issue_id: str | None`; `Store.record_session(sid, issue_id: str | None, root_comment_id, kind, plugin_created=False)` raising `ValueError` when `issue_id is None` and `kind != "chat"`; `Store.chat_context_shown(sid: str) -> set[str]`; `Store.mark_chat_context(sid: str, keys: Iterable[str]) -> None`.

- [ ] **Step 0: Verify the spec's §9 assumptions (STOP as BLOCKED if either fails)**
  1. Run `grep -n "issue_id" hermes_linear/*.py`. List in the report every reader of `SessionRow.issue_id` or `StartTurn.issue_id` that spec §3.1 does not name.
  2. Read `~/.hermes/hermes-agent/gateway/session.py`, where the session key is built from `chat_id`. Confirm that nothing splits `chat_id` on `:`.

  Put both results in the report. A reader §3.1 misses is not a blocker: list it for Task 3.
- [ ] **Step 1: Write the failing tests** in `tests/test_store.py`:
  - `test_migration_v1_to_v2_keeps_rows`: build a v1 database with the CURRENT `sessions` DDL. Copy it from `git show db6e2f0:hermes_linear/store.py` into the test as a literal, with `user_version = 1`. Insert one row of each kind (`delegation`, `mention`, `comment`, `plugin`, one with `plugin_created=1`). Open it with `Store(conn)` and assert:
    - every row comes back equal;
    - `PRAGMA user_version` is 2;
    - inserting a `chat` row with NULL issue works.

    Then open it a second time and assert the rows are unchanged, with no error.
  - `test_record_session_null_issue_only_for_chat`: `record_session("s1", None, None, "chat")` succeeds and `session("s1").issue_id is None`. `record_session("s2", None, None, "mention")` raises `ValueError`.
  - `test_chat_context_round_trip`: `mark_chat_context("s1", ["issue:a", "raw:x"])` then `chat_context_shown("s1") == {"issue:a", "raw:x"}`. Marking the same key twice is a no-op. Another sid's set is empty.
- [ ] **Step 2: Run them, expect FAIL** — `.venv/bin/pytest -q tests/test_store.py -k "migration_v1_to_v2 or null_issue or chat_context"`.
- [ ] **Step 3: Implement.**
  - New `_SCHEMA` sessions DDL: `issue_id TEXT` (nullable), `kind CHECK (kind IN ('delegation','mention','comment','plugin','chat'))`, plus the table `chat_context(agent_session_id TEXT NOT NULL, entry_key TEXT NOT NULL, shown_at REAL NOT NULL, PRIMARY KEY (agent_session_id, entry_key))`.
  - Migration in `__init__`, run when `user_version < 2` and the stored sessions DDL (`sqlite_master.sql`) lacks `'chat'`. In one transaction:
    - `CREATE TABLE sessions_new` with the new DDL;
    - `INSERT INTO sessions_new SELECT * FROM sessions`;
    - `DROP TABLE sessions`, then `ALTER TABLE sessions_new RENAME TO sessions`;
    - recreate any index on `sessions` that `_SCHEMA` defines.
  - Then set `user_version = 2`. A fresh database gets version 2 directly.
- [ ] **Step 4: Run `tests/test_store.py` and the full suite, expect PASS.**
- [ ] **Step 5: Commit** — `git commit -m "store: chat sessions with no issue, chat_context table (<sub-ticket ID>)"`.

### Task 2: Router, models and the chat key — RET-331

**Files:**
- Modify: `hermes_linear/models.py` (`StartTurn.issue_id: str | None`), `hermes_linear/router.py` (`_agent_session_event`, new `chat_issue`, `chat_chat_id`, `chat_header`), `hermes_linear/agent_tools.py` (`_issue_of` → `router.chat_issue`), `hermes_linear/adapter.py` (`get_chat_info`)
- Test: `tests/test_router_agent.py`, `tests/test_adapter_inbound.py` (get_chat_info), `tests/test_agent_tools_runtime.py` (`_issue_of`)

**Interfaces:**
- Consumes: Task 1 `record_session(..., None, ..., "chat")`.
- Produces:
  - `router.CHAT_PREFIX = "chat:"`;
  - `router.chat_chat_id(sid: str) -> str`;
  - `router.chat_issue(chat_id: object) -> str | None`, which is `None` for `chat:` keys and for empty input, else the part before the first `:`;
  - `router.chat_header(sid: str, author: str) -> str`;
  - chat turns: `StartTurn(issue_id=None, chat_id="chat:<sid>", thread_id=None, ...)`.

- [ ] **Step 1: Write the failing tests** in `tests/test_router_agent.py`. Use payloads shaped like the existing ones minus `issue`/`issueId`.
  - `test_chat_created_starts_turn`: the decisions are exactly `[StartTurn]`, with `issue_id is None`, `chat_id == "chat:<sid>"`, `thread_id is None`, `first_turn is True`, and the text starting with `[Linear chat · session <sid> · Mike]\n\n` followed by the `promptContext`. The store has a `chat` row with NULL issue and no ticket row.
  - `test_chat_created_without_prompt_context_uses_activity_body`: then `agentSession.comment.body`, then empty.
  - `test_chat_prompted_starts_turn`: `first_turn is False`, the body is the activity content.
  - `test_prompted_unknown_chat_routes_as_chat`: no store row exists beforehand; the result is the same as the previous test.
  - `test_chat_refused_actor`: `allowed` returns False, so the result is `[Refuse(sid, REFUSAL_TEXT)]`.
  - `test_chat_stop_and_dismissal`: `signal: stop` gives `[Interrupt(sid)]`; `dismissedAt` set gives `[Interrupt(sid)]`.
  - `test_chat_select_answer`: with a pending control for the sid, the result is `[ResolveControl(...)]`.
  - `test_chat_no_ticket_side_effects`: no `SetMode`, `SetTitle`, `AwaitDelegation` or `LinkPR` in any chat result.
  - `test_chat_created_logs_payload_info`: caplog INFO holds `chat session <sid> created (no issue)`, and a 30,000-character payload is cut to 20,000.
  - `test_no_session_id_warns`: an event with neither a session id nor an activity session id gives an `Ignore`, plus a WARNING whose text holds the action and the key names but none of the values.
  - `test_chat_issue_helper`: `chat_issue("chat:abc") is None`, `chat_issue("i1:2") == "i1"`, `chat_issue("i1") == "i1"`, `chat_issue(None) is None`.
  - In `tests/test_adapter_inbound.py`, `test_get_chat_info_chat_key`: `name == "Linear chat abcdef12"` for `chat:abcdef1234…`.
- [ ] **Step 2: Run them, expect FAIL.**
- [ ] **Step 3: Implement.**
  - In `_agent_session_event`, after the dismissal block: when `sid` is set and there is no issue id, call `_chat_event(event, ctx, sid, session, activity)`. Order inside it:
    - record the `chat` session;
    - check the actor;
    - on `created`, log INFO with the capped payload, using `json.dumps(event, default=str)[:20000]`;
    - `prompted` with a stop signal → `Interrupt`;
    - a pending control → `ResolveControl`;
    - otherwise `StartTurn`.
  - The no-sid `Ignore` logs at WARNING.
  - `agent_tools._issue_of` delegates to `router.chat_issue`. `get_chat_info` uses `chat_issue`; for a chat it returns the name above with `"type": "dm"`.
- [ ] **Step 4: Run the full suite, expect PASS.** Existing tests that build `StartTurn` keep working, since the field only widens.
- [ ] **Step 5: Commit** — `git commit -m "router: answer agent sessions with no issue as chats (<sub-ticket ID>)"`.

### Task 3: Guards — ticket-only paths skip chats — RET-332

**Files:**
- Modify: `hermes_linear/questions.py`, `hermes_linear/outbound.py` (around lines 586, 705, 851, 871–875), `hermes_linear/adapter.py` (around lines 575–615: `_restore_plan`, the controls fan-out, `LinkPR`; `_enqueue_turn`), `hermes_linear/turns.py` (`_hand_off`: pending context, snapshot, `_auto_start`), `hermes_linear/sessions_open.py` (`_start_answer_turn`, R2).
- Test: `tests/test_pending_questions.py`, `tests/test_adapter_outbound.py`, `tests/test_adapter_carry.py` (or the file that holds the `_hand_off` tests; grep `pending_context_batch` in `tests/`).

**Interfaces:**
- Consumes: Task 1 `SessionRow.issue_id: str | None`; Task 2 `StartTurn.issue_id: str | None`.
- Produces: `turns.TurnEngine._hand_off` branches on `d.issue_id is None` (a chat) before any ticket call. Task 4 inserts the chat-context step at exactly that branch.

- [ ] **Step 1: Write the failing tests:**
  - `test_blocked_label_skipped_for_chat`: a clarify going pending in a chat session makes no `issue_get` / label call on the fake client, and doesn't raise.
  - `test_outbound_chat_session_no_ticket_reads`: an agent response and a todo-tool `finish` event in a chat session never call `controls_for_issue(None)`, `mark_superpowers` or `plans.request`. The todo plan write still happens, keyed by session.
  - `test_hand_off_chat_skips_ticket_context`: a chat `StartTurn` with `first_turn=True` makes no `pending_context_batch`, `issue_snapshot` or auto-start call. The text handed to the gateway equals `d.text`.
  - `test_restore_plan_and_controls_skip_chat`: the adapter paths at `adapter.py` ~575–615 with a chat session row do nothing and don't raise.
  - `test_answer_turn_in_chat` (Ruling R2): `sessions_open._start_answer_turn` for a `ResolveControl` on a chat session enqueues `StartTurn(issue_id=None, chat_id=router.chat_chat_id(sid), thread_id=None, text=router.chat_header(sid, author) + "\n\n" + body, first_turn=False)` instead of dropping it with "no session or ticket". The existing ticket behaviour is unchanged.
- [ ] **Step 2: Run them, expect FAIL** (most raise on `None` today, or call the client).
- [ ] **Step 3: Implement** each guard as an early return / skip when the issue id is `None`. Add no new behaviour, except the chat branch in `_start_answer_turn` (R2). In `adapter._enqueue_turn`, skip `cancel_delegation_timer` when `d.issue_id is None`.
- [ ] **Step 4: Run the full suite, expect PASS.**
- [ ] **Step 5: Commit** — `git commit -m "guards: ticket-only paths skip chat sessions (<sub-ticket ID>)"`.

### Task 4: Chat context block — RET-333

**Files:**
- Create: `hermes_linear/chat_context.py` (pure: entry keys and rendering)
- Modify: `hermes_linear/linear_client.py` (`QUERY_SESSION_CONTEXT`, `QUERY_ISSUES_BRIEF`, `QUERY_PROJECTS_BRIEF`, three methods), `hermes_linear/turns.py` (`_hand_off` chat branch, marking after admission), `hermes_linear/adapter.py` (wire the fetcher into `TurnEngine` the way `snapshot=` is wired at line 118)
- Test: create `tests/test_chat_context.py`; add the turn-engine cases to the `_hand_off` test file from Task 3; add the client cases to `tests/test_linear_client.py`.

**Interfaces:**
- Consumes: Task 1 `chat_context_shown` / `mark_chat_context`; Task 3's chat branch in `_hand_off`.
- Produces:
  - `chat_context.entry_key(entry: object) -> str`: `issue:<id>` when `issueId` is set or `type == "issue"` with `id`; `project:<id>` the same way for projects; otherwise `raw:` + the first 12 hex of the sha1 of `json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)`.
  - `chat_context.select_new(context: object, shown: set[str], limit: int = 20) -> tuple[list[tuple[str, object]], int]`: the new `(key, entry)` pairs in order, plus the count left over. A non-list `context` counts as `[]`.
  - `chat_context.render(new: list[tuple[str, object]], issues: dict[str, dict], projects: dict[str, dict], more: int) -> str`: the block from spec §5.5. It returns `""` when `new` is empty.
  - `LinearClient.session_context(sid: str) -> dict` (`{"context": …, "sourceMetadata": …}`), `LinearClient.issues_brief(ids: list[str]) -> dict[str, dict]` and `LinearClient.projects_brief(ids: list[str]) -> dict[str, dict]`, keyed by id.

- [ ] **Step 1: Write the failing tests** in `tests/test_chat_context.py`:
  - `test_entry_keys`: one case per key rule, and the same dict in a different key order gives the same `raw:` key.
  - `test_render_known_entries`: the exact lines `- Issue RET-12 · Fix login · In Progress · https://x/RET-12` and `- Project hermes-linear · Started · https://x/p`, under the header `Chat context (attached in Linear):`.
  - `test_unreadable_id`: the line is `- Issue <id> (not readable)`.
  - `test_unknown_entry_raw_json_capped`: a 5,000-character entry renders as `- Other: ` plus 2,000 characters plus `…`.
  - `test_over_limit`: 25 new entries give 20 lines plus `(5 more not shown)`, and `select_new` returns `more == 5`.
  - `test_context_not_a_list`: `None`, `{}` and `"x"` each give no entries and `""`.
  - `test_dedup`: keys in `shown` are skipped.

  Turn-engine tests (fake client and store):
  - `test_chat_turn_prepends_block_and_marks_after_admission`: the block comes before `d.text` with one blank line between, and the keys are marked only after admission.
  - `test_chat_turn_not_admitted_marks_nothing`.
  - `test_chat_turn_context_query_fails`: the fake raises `LinearError`, or sleeps past 10 s on an injected timeout. The text is `d.text`, there is one WARNING, and the turn still starts.
  - `test_first_context_read_logs_info`: on the first chat turn (nothing shown yet), INFO holds the raw `context` and `sourceMetadata`, capped at 20,000.

  Client test: each method sends its query with the expected variables, and `ids=[]` makes no request.
- [ ] **Step 2: Run them, expect FAIL.**
- [ ] **Step 3: Implement.**
  - The queries:
    - `agentSession(id: $id) { context sourceMetadata }`;
    - `issues(filter: {id: {in: $ids}}, first: 50) { nodes { id identifier title url state { name } } }`;
    - `projects(filter: {id: {in: $ids}}, first: 50) { nodes { id name url status { name } } }`.
  - In `_hand_off`'s chat branch, under `asyncio.wait_for(..., 10)`, do the context read, `select_new`, the two brief reads (skipped when they have no ids) and `render`. Any exception means no block and one WARNING with the type name. Keep the keys on the `Turn`, and call `mark_chat_context` where `consume_context` is called today for ticket turns (after the admission check).
- [ ] **Step 4: Probe the three queries live as the app.** Write a scratch script that imports the worktree's `QUERY_*` constants and runs each through `~/.hermes/profiles/neo/skills/software-development/hermes-linear-dev/scripts/linear-query.py` via `subprocess`. Use this ticket's own agent session id `410865f2-e8ac-4337-bbdb-22c3a74e7ed2`, plus one issue and one project id from the test project. Expected: no GraphQL errors, and `context` is `[]`. Paste the output into the report.
- [ ] **Step 5: Run the full suite, expect PASS.**
- [ ] **Step 6: Commit** — `git commit -m "chat context: list attached issues and projects each turn (<sub-ticket ID>)"`.

### Task 5: Tools in a chat — every write asks — RET-334

**Files:**
- Modify:
  - `hermes_linear/agent_tools.py`: `ToolContext.chat`, `_resolve`, new `_treeless`, `_writable`, `_create`, the owned-recording sites near lines 847 and 1120, `_ticket_only` refusal, the `linear_sync_*` / `linear_task_state` / `linear_session_link` handlers;
  - `hermes_linear/tools_attach.py` (line ~129);
  - `hermes_linear/tools_document.py` (lines ~156, 169, 190–194);
  - `hermes_linear/tools_project.py` (`_project` default ~161–175, `_writable` ~201);
  - `hermes_linear/sync.py`, if the sync tools' session check lives there (grep `NOT_LINEAR_SESSION`).
- Test: `tests/test_agent_tools_gate.py`, `tests/test_tools_document.py`, `tests/test_tools_attach.py`, `tests/test_tools_project.py`, `tests/test_sync_spec.py`, `tests/test_task_state.py`.

**Interfaces:**
- Consumes: Task 2 `router.chat_issue`, `router.CHAT_PREFIX`.
- Produces:
  - `ToolContext.chat: bool = False`, set by `_resolve` when the found turn's chat id starts with `chat:`; then `session_issue_id is None` and `is_linear is True`. Since Task 2 makes `_issue_of` return `None` for chat keys, `_lookup` must carry the raw chat id (`Target.key[0]`) alongside the issue so `_resolve` can tell "chat turn found" from "no turn found" (Ruling R1).
  - `agent_tools._treeless(ctx: ToolContext) -> bool`, which is `ctx.outside or ctx.chat`.
  - `agent_tools.CHAT_NO_TICKET` (the message in Global Constraints) and `agent_tools._ticket_only(ctx) -> dict | None`, which returns the refusal dict for a chat.

- [ ] **Step 1: Write the failing tests.** Use the RET-148 outside tests in `tests/test_agent_tools_gate.py` as the pattern: same fakes, with a chat context in place of an outside one. All of these run with `chat=True`, `is_linear=True`, `session_issue_id=None` and a session key.
  - `test_chat_comment_asks`: `linear_comment` on any issue answers `APPROVAL_REQUIRED` with `REQUIRED_TEXT` (not `_OUTSIDE`) and writes nothing. The stored request's message is the Linear one.
  - `test_chat_issue_update_asks_then_writes`: after `take_armed_request` arms it, the identical call writes only the approved issue.
  - `test_chat_create_no_parent_uses_defaults`: the destination is `default_team` / `default_project` and is a target, with no origin footer in the description.
  - `test_chat_approved_create_records_nothing`: after the approved create, `store.created_by(...)` is unchanged and no `created_documents` row is added (also for `linear_document create`).
  - `test_chat_setting_is_out_of_scope_writes`: `out_of_scope_writes: deny` gives `OUT_OF_SCOPE` and `allow` writes. `outside_session_writes` has no effect in a chat.
  - `test_chat_rule_key_is_linear`: `tool_approval.rule_key(..., outside=False)` is used. Assert through `_approve_directive` with `HERMES_SESSION_PLATFORM=linear` patched; the key has no `:outside:`.
  - `test_chat_ticket_only_tools_refuse`: `linear_sync_spec`, `linear_sync_plan`, `linear_task_state` and `linear_session_link` each return exactly the Global Constraints refusal. So does `linear_attach` with no `id`.
  - `test_chat_project_default_needs_arg`: `linear_project post_update` with no `project` and no `default_project` gives `PROJECT_NOT_FOUND` with candidates (the `outside` behaviour).
  - `test_resolve_sets_chat`: `_resolve` with a turn keyed `chat:s1` gives `chat=True, session_issue_id=None`.
- [ ] **Step 2: Run them, expect FAIL.**
- [ ] **Step 3: Implement.** Replace each `ctx.outside` that means "no tree" with `_treeless(ctx)`. These are:
  - `_writable` (line 580);
  - `_create` (805, 815, 822);
  - the `created_issues` recording guard (847);
  - documents (1120; `tools_document.py` 156, 169, 190, 194);
  - `tools_project._project` (161, 166) and its `_writable` check (201).

  Leave every "off Linear" use on `ctx.outside`: lines 522, 524, 530, 548 and 550, the footer at 833 and 1009, and `REQUIRED_TEXT_OUTSIDE`. Ticket-only handlers call `_ticket_only(ctx)` first.
- [ ] **Step 4: Run the full suite, expect PASS** (the RET-148 outside tests unchanged), then `hermes plugins validate .`.
- [ ] **Step 5: Commit** — `git commit -m "tools: in a chat every write asks; ticket-only tools refuse (<sub-ticket ID>)"`.

### Task 6: Docs — README row and platform hint — RET-335

**Files:**
- Modify: `README.md` (behaviour table after the "@mention the agent on a ticket that isn't delegated" row), `hermes_linear/plugin.py` (`PLATFORM_HINT`)
- Test: `tests/test_plugin_register.py` (the hint-sentence list near line 381; `EXPECTED_HINT` near 132)

**Interfaces:**
- Consumes: the behaviour of Tasks 2–5 (check every sentence against the code).

- [ ] **Step 1: Write the failing test.** Add the sentence `In a Linear chat with no ticket (turn header \`[Linear chat …]\`) every Linear write asks a human first, and the sync, task-state and session-link tools don't apply.` to the pinned-sentence list, and update `EXPECTED_HINT`.
- [ ] **Step 2: Run it, expect FAIL.**
- [ ] **Step 3: Implement.**
  - Append the sentence to `PLATFORM_HINT`.
  - Add the README row: `| Chat with the agent from Workbench, with no ticket | The chat gets its own session. Each turn lists the issues and projects newly attached to the chat, and every Linear write asks first. |`.
  - Under the README's write-scope section, add one sentence: a chat has no tree, so every write asks under `out_of_scope_writes`.
  - Follow the README style rule: one or two sentences per row.
- [ ] **Step 4: Run the full suite and `hermes plugins validate .`, expect PASS.**
- [ ] **Step 5: Commit** — `git commit -m "docs: chats with no issue in README and platform hint (<sub-ticket ID>)"`.
