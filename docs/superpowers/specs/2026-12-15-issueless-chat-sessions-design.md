# Agent sessions with no issue (Workbench chats) — design

Linear: RET-309

Status: approved in the RET-309 thread (Q1–Q3 and design sections 1–2), 2026-12-15.
Sub-project A, second in build order, of the RET-296 umbrella (Linear Workbench). Research:
the `Research: Linear Workbench` document on RET-296.

## Goal

When Linear sends an agent session that has no issue (a Workbench chat, or a chat scoped to a
project or team), the app answers it instead of dropping it. The agent sees the issues and
projects attached to the chat, and every Linear write it makes asks a human first.

Success means:

- an issueless session gets a reply instead of going `stale`;
- its turns run in one Hermes session per chat, across restarts;
- every gated write in it asks Allow once / Deny in the chat;
- the first real one is logged in full, so we learn its shape.

Constraints: public Hermes plugin API only, no core changes. Nothing changes for sessions that
have an issue.

## Decisions

| # | Question | Decision |
|---|---|---|
| Q1 | Probe before building | Probed, then built blind. In this workspace Workbench offers no way to start a chat with any agent (no New chat, `B` does nothing). A project-comment @mention is a plain Comment webhook, not a session (see Facts). |
| Q2 | Write scope with no ticket | Every write asks, in the chat: an empty tree under `out_of_scope_writes`, with the Linear Allow once / Deny select. Ticket-only tools refuse. |
| Q3 | How the agent sees attached context | A compact list, re-read on every turn. Only entries not shown before go into a turn. |
| S1 | Routing, keys, store, logging | §1–§4 as written. |
| S2 | Turn content, tools, docs, tests | §5–§8 as written. |

## Facts measured before the design (2026-12-15)

- All 66 agent sessions the app can see (Neo, Raymond, Linear's own agent) have an issue, and
  `context` is `[]` on every one. No issueless session has ever existed in this workspace.
- `AgentSession.issue`, `comment` and `url` are nullable. `context` is untyped JSON, documented
  as "issues or projects referenced in chat"; its entry shape is unknown. `sourceMetadata` is
  JSON too (for a comment session: `{"type": "comment", "agentSessionMetadata":
  {"sourceCommentId": …}}`).
- The webhook payload carries neither `context` nor a project. Both are read with
  `agentSession(id){ context sourceMetadata }`.
- No mutation creates a session without an issue or a comment. The plugin can answer such
  sessions, never open them.
- `@neo hi` in a project's comment box (probe, 03:39:50 UTC) produced a Comment webhook with
  `projectId` set and `issue: null` (dropped as "comment not on an issue"), plus a
  `projectCommentMention` notification. It created no agent session. Project-comment mentions are
  out of scope here (see Out of scope).
- Plugin INFO lines do reach neo's `gateway.log` (357 of them on 2026-12-15).
- Today `router.py:201` returns `Ignore("agent session event without session or issue")`, which is
  logged at DEBUG only.

## 1. Routing (`router._agent_session_event`)

A `created` or `prompted` event that has a session id but no issue id (neither
`agentSession.issueId` nor `agentSession.issue.id`) is a **chat**. That includes a `prompted`
event for a chat the store has never seen (for example, one created before the deploy).

- Ruling R4: an issueless event whose session id the store already holds with an issue (a ticket
  session) is not a chat. It takes the ticket path with the stored issue, and its row is never
  rewritten as `chat`.
- The dismissal and stop handling at the top of the handler is unchanged: it runs before the
  issue check and is keyed by session id.
- The store records the session as kind `chat` with `issue_id` NULL. No ticket placeholder is
  made.
- Access is unchanged. On `created` the actor is `creatorId`, on `prompted` it is the activity's
  user. A missing or denied actor gets the usual `Refuse`.
- `prompted`: a `stop` signal gives `Interrupt`, and an answer to a pending select gives
  `ResolveControl`, exactly as today (both are looked up by session id).
- Anything else gives `StartTurn` with:
  - `issue_id=None`, `chat_id=chat:<sid>`, `thread_id=None`;
  - `first_turn` true on `created`, false on `prompted`;
  - text `[Linear chat · session <sid> · <author>]`, a blank line, then the body.
- The body on `created` is the `promptContext` when Linear sends a non-empty one. Otherwise it
  is the activity body, else `agentSession.comment.body`, else empty. On `prompted` the body is
  the activity body, as today.
- Never for a chat: `SetMode`, `SetTitle` (Linear titles chats itself), the task-ticket check
  (RET-107), `AwaitDelegation`, `LinkPR`, the auto-start to a started state.

An event with **no session id** at all stays an `Ignore`, now logged at WARNING with the action
and the key names of `agentSession` and `agentActivity` (never values).

## 2. Hermes session key

`chat_id = chat:<agentSessionId>`, no thread: one Hermes session per chat, derived only from the
payload, so it survives restarts.

Two places read the issue as the part of a chat id before `:`: `agent_tools._issue_of` and
`adapter.get_chat_info`. Both call one new helper, `router.chat_issue(chat_id) -> str | None`. It
returns `None` for a `chat:` key and the issue part otherwise. `get_chat_info` names a chat
`Linear chat <first 8 chars of sid>`.

## 3. Store

- `sessions.kind` accepts `chat`, and `sessions.issue_id` becomes nullable. SQLite cannot change
  a CHECK constraint or NOT NULL in place, so the migration rebuilds the table:
  - create `sessions_new` with the new schema;
  - copy every row;
  - drop the old table and rename the new one;
  - recreate its indexes, in one transaction.

  The migration runs once and is guarded by `PRAGMA user_version` (bumped by one).
- `SessionRow.issue_id` becomes `str | None`. `record_session` accepts `None` only with kind
  `chat`.
- New table `chat_context(agent_session_id TEXT, entry_key TEXT, shown_at REAL, PRIMARY KEY
  (agent_session_id, entry_key))`, with `chat_context_shown(sid) -> set[str]` and
  `mark_chat_context(sid, keys)`.

### 3.1 Guards

Every reader of `SessionRow.issue_id` or `StartTurn.issue_id` returns early, or skips the
ticket part, when it is `None`:

- `questions` Blocked-label target (`_target`, `set_blocked`): no label, since there is no ticket;
- `outbound`: the `controls_for_issue` fan-out, the ticket lookup for display, `mark_superpowers`,
  and the superpowers plan writer (`plans.request`);
- `adapter`: the `controls_for_issue` and `_restore_plan` paths, and `LinkPR`;
- `turns._hand_off`: the pending-context digest, the issue snapshot and `_auto_start`. A chat runs
  §5 instead.
- `sessions_open._start_answer_turn` (found in Task 1, ruling R2): the answer to a pending select
  in a chat starts a chat turn (`chat:<sid>`, chat header) instead of being dropped for having no
  ticket. `adapter._enqueue_turn` skips the delegation-timer cancel.

The plan checklist from the agent's todo tool still works, because it is keyed by session.

## 4. Logging

- Every chat `created` logs one INFO line: `linear: chat session <sid> created (no issue);
  payload=<json>`. The JSON is capped at 20,000 characters. Chats are rare, so there is no
  once-only flag. It is logged before the actor check (ruling R3), so a refused chat is logged too.
- The first context read for that session (§5) logs one INFO line with the raw `context` and
  `sourceMetadata` JSON, with the same cap.
- The no-session-id Ignore is logged at WARNING (§1).

## 5. Chat context (adapter, at hand-off)

On every chat turn (`created` and `prompted`), before the turn is handed to the gateway:

1. One query, `agentSession(id: $sid){ context sourceMetadata }`, with a 10 s limit. If it fails,
   the turn runs without a context block, logs one WARNING with the error type, and the next turn
   retries. A turn is never failed over it.
2. Each entry of `context` (a list; anything else counts as empty) gets a stable key:
   - `issue:<id>` when the entry has `issueId`, or `type` is `issue` and it has `id`;
   - `project:<id>` the same way for projects;
   - otherwise `raw:<sha1 of the canonical JSON, first 12 hex>`.
3. The entries already in `chat_context_shown(sid)` are dropped. At most 20 new entries are kept,
   in `context` order.
4. Recognised ids are resolved in at most two reads: `issues(filter:{id:{in:[…]}})` for
   identifier, title, state name and url, and `projects(filter:{id:{in:[…]}})` for name, status
   name and url. An id that doesn't resolve is shown as `Issue <id> (not readable)`.
5. The block goes above the user's message:

   ```
   Chat context (attached in Linear):
   - Issue RET-12 · Fix login · In Progress · https://linear.app/…
   - Project hermes-linear · Started · https://linear.app/…
   - Other: {"type":"…",…}
   ```

   A raw entry is its canonical JSON, cut to 2,000 characters with `…`. Over 20 new entries, a
   last line says `(N more not shown)`, and those stay unmarked so they show next turn.
6. The keys shown are recorded with `mark_chat_context` only after the gateway admits the turn,
   at the same point where pending context is consumed today. A turn that isn't admitted shows
   them again next time.

The agent reads detail with `linear_issue_get` / `linear_project get`.

## 6. Tools (`agent_tools` and tool modules)

- `ToolContext` gets `chat: bool = False`. `_resolve` sets it when the in-flight turn's key is a
  `chat:` key. `session_issue_id` is `None` then, and `is_linear` stays true.
- Gated writes in a chat use the "empty tree" logic that RET-148 built for `outside`:
  - `_writable` records every issue on a first pass and writes only approved ones;
  - `_create` with no parent takes `default_team` / `default_project` (`_outside_base`), and the
    destination is always a target;
  - the documents path in `tools_document` follows the same rule.

  A shared predicate `_treeless(ctx) = ctx.outside or ctx.chat` replaces the `ctx.outside`
  checks that mean "no tree". The checks that mean "off Linear" stay on `ctx.outside`. Those
  are: the `outside_session_writes` setting, its `deny` refusal, `REQUIRED_TEXT_OUTSIDE`, the
  `:outside:` approval key and the origin footer.
- So in a chat:
  - the setting is `out_of_scope_writes`;
  - the select is the Linear Allow once / Deny in the chat;
  - the approval keys are the Linear ones;
  - no footer is added;
  - created issues and documents are **not** recorded as owned (`created_issues`,
    `created_documents`), so the next write to them asks again.
- Ticket-only tools (`linear_sync_spec`, `linear_sync_plan`, `linear_task_state`,
  `linear_session_link`) answer `{"ok": false, "error": "NOT_LINEAR_SESSION", "message": "This
  Linear chat has no ticket; this tool works only in a ticket's session."}`.
- `linear_attach` with no `id` targets the session ticket today, so in a chat it answers
  `NOT_LINEAR_SESSION` (same message). With an `id`, it is gated like the other writes.
- `linear_project` writes already ask in every session; nothing changes there. Reads are
  unchanged.

## 7. Docs

- README: a behaviour-table row, "Chats with no issue": answered in their own session, attached
  issues and projects listed each turn, every write asks.
- `PLATFORM_HINT`: one sentence: "In a Linear chat with no ticket (turn header `[Linear chat …]`)
  every Linear write asks a human first, and the sync, task-state and session-link tools don't
  apply." It is pinned by a test, like the hint's other sentences.
- The plugin skill (`manage-superpowers`, at its 150-line cap) is not changed: it is about
  ticket builds, and the hint carries the chat rule.

## 8. Testing

Unit (pytest, existing fakes):

- Router: chat `created` with and without `promptContext`; chat `prompted`; `prompted` for an
  unknown chat; refusal; stop; dismissal; select answer; no `SetMode`/`SetTitle`/ticket row; the
  no-session-id WARNING.
- Store: the migration from the current schema, on a database with real rows of each kind
  (rows and indexes kept, `user_version` bumped, a second open is a no-op); `record_session`
  with `None` only for `chat`; `chat_context` round trip.
- Guards: each reader in §3.1 with a chat session does nothing ticket-related and doesn't raise.
- Context: known issue and project, unknown entry, an entry over 2,000 characters, more than 20
  entries, dedup across turns, a non-list `context`, failed query, a turn not admitted (keys not
  marked).
- Tools: in a chat, `linear_comment` / `linear_issue_create` / `linear_issue_update` /
  `linear_document create` answer `APPROVAL_REQUIRED`. The approved re-call writes and records
  nothing as owned. Each ticket-only tool refuses. A no-parent create goes to the default
  team/project. Outside-session behaviour is unchanged (the existing RET-148 tests pass).
- Session key: `chat_issue`, `_issue_of`, `get_chat_info` for both key forms.

### 8.1 Live test

Linear gives no way to start an issueless session in this workspace. The API can't create one
either. So the live run is a **replayed webhook**, signed with the profile's webhook secret and
posted to the listener. It is a `created` event with no issue, a made-up session id and Mike as
the creator.

Expected:
- the INFO payload line in `gateway.log`;
- a `sessions` row of kind `chat`;
- a turn that starts under `chat:<sid>`;
- the context query answers NOT_FOUND, giving one WARNING and no context block;
- the reply fails at Linear, because the session doesn't exist.

Not covered live: posting into a real chat, the select in a real chat, the real shape of
`context`. Unit tests cover the first two. The PR body lists all three.

Then a regression pass on real sessions in the test project: one delegation and one @mention
still work as before.

## 9. Verify during implementation

- ~~The listener's signature check.~~ Checked while writing the spec. The `Linear-Signature`
  header is the hex HMAC-SHA256 of the raw body under the profile's webhook secret, and the
  payload's `webhookTimestamp` must fall within the replay window (`listener.py:48`, `:252`). The
  replay script lives in scratch, not the repo.
- **That nothing else reads `StartTurn.issue_id` or `SessionRow.issue_id`.** Check with
  `grep -n "issue_id"` across `hermes_linear/` against §3.1.
- **That the Hermes session key built from `chat:<sid>` has no `:`-splitting consumer in core.**
  Check `gateway/session.py` key building: the chat id is opaque there.

## Out of scope

- Project-comment @mentions (Comment webhooks with `projectId` and no issue). They are a
  separate gap for C/D or a ticket of their own.
- Opening issueless sessions (no API).
- Documents, initiatives and files in chat (C and D).
