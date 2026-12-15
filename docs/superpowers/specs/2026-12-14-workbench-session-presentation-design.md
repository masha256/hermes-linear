# Workbench session presentation: title, plan, PR link, continue, dismissal — design

Linear: RET-308

Status: approved in the RET-308 thread (Q1–Q5 and design sections 1–2), 2026-12-14.
Sub-project B, the first in build order, of the RET-296 umbrella (Linear Workbench). Research:
the `Research: Linear Workbench` document on RET-296.

## Goal

Neo's sessions read well in Linear Workbench and the agent panel:

- a real title on delegation sessions;
- a live checklist of the superpowers stages (Design → Spec → Plan → T1…Tn → PR);
- the PR on the session as soon as it is attached;
- agent commentary shown as replies that don't end the turn;
- dismissal and stop that end cleanly.

Success means each behaviour is verified on live sessions in the test project.

Constraints: public Hermes plugin API only, no core changes. Every write is made as the app.
A presentation write never fails a tool call or a turn.

## Decisions

| # | Question | Decision |
|---|---|---|
| Q1 | Who owns the session plan on a "Build with hermes" ticket | The plugin derives it from Linear, starting when the session loads `linear:manage-superpowers`. The todo tool no longer writes that session's plan. Other sessions keep the todo plan. |
| Q2 | Session title (`summary`) | Delegation sessions only: `<ID> · <ticket title>`, set once on the first turn and never rewritten. @mention sessions keep Linear's auto title. |
| Q3 | When the PR goes on the session | When `linear_attach` links a PR, or when the attachment webhook delivers a PR on a delegated ticket. Either way, the plan's PR entry completes. |
| Q4 | What `continue` is used for | Agent commentary only (Hermes interim assistant messages). Status lines stay ephemeral thoughts. |
| Q5 | Dismissal and stop | (a) Detect dismissal, interrupt, and post no "Stopped."; log unhandled session actions at WARNING. (b) Un-delegation stops only sessions with a turn running or queued. (c) One test per stop path. |
| S1+ | Select options longer than 256 characters (found in this thread) | A separate task in this ticket: numbered short values, full choices in the body, and the answer maps back to the full choice. |

## Facts measured before the design (2026-12-14, on this session `2b23d741…`)

- `agentSessionUpdate.summary` was accepted and stored. Linear had auto-titled the session
  "Workbench session presentation controls" within a second of creation. The input
  description says: 1–255 characters, no line breaks; only the owning app or the creator
  can set it; setting it does not acknowledge the session.
- `agentSessionUpdate.plan` with 5 entries was accepted and stored as
  `{entries, updatedAt}`. Per the input description, null clears the plan, and a non-null
  plan is ignored while the session is in `error`.
- An `agentActivityCreate` of type `response` with `signal: continue` was accepted. The
  session stayed `active` and `endedAt` stayed null.
- `AgentActivitySignal` has the values `stop`, `continue`, `auth` and `select`.
- A `select` elicitation whose option `value` is over 256 characters fails with
  `INPUT_ERROR`: "[options.0.value]: Value length cannot exceed 256 characters". Hermes then falls
  back to a text prompt and times out after its default clarify timeout of 90 s. The
  plugin dropped the control row on the failed post, so the agent saw `timed_out`
  instead of `pending`.
- `AgentSession.dismissedAt`: "Dismissal stops its work and removes the issue delegate if
  no other active session needs it." No dismissal webhook is documented.
- In this workspace, PRs reach tickets only through Neo's `linear_attach`
  (`attachmentLinkGitHubPR`). RET-256's PR attachment has `sourceType: api` and creator Neo.

## 1. Session plan (Q1)

New module `hermes_linear/presentation.py`, which holds the pure builders and the rebuild
coroutine.

### 1.1 Which sessions

- A session becomes a **superpowers session** when a turn of it finishes a `skill_view`
  call whose `name` argument is `linear:manage-superpowers` (or ends in
  `manage-superpowers`). The existing tool hook (`Outbound.tool_event`, phase `finish`,
  result not an error) sees that call.
- The new store table `superpowers_sessions(agent_session_id PRIMARY KEY, issue_id, at)`
  records it, so the mark survives restarts and reconnects.
- For a superpowers session, `tool_event` skips the todo-tool plan write. All other
  sessions keep today's todo plan.

### 1.2 When it is rebuilt

The plan is rebuilt after each of these, when it succeeds (the result JSON has `ok: true`
for the `linear_*` tools):

- the skill load above (this also marks the session);
- `linear_sync_spec`, `linear_sync_plan` and `linear_task_state`;
- `linear_attach` with a GitHub PR URL (§3.1);
- a PR attachment webhook (§3.2), when the target session is a superpowers session.

A rebuild targets the turn's agent session, plus the ticket's newest delegation session
when that is a different superpowers session. A sync from an @mention thread then also
updates the build's own checklist.

Each rebuild is queued on the existing per-session write queue (`_SessionWrites`), so it
never races the session's activities. A rebuild already queued for a session absorbs any
later request (one pending flag per session): it reads Linear only when it runs.

### 1.3 What it reads

One read of the session ticket (`issue(id)`):

- `documents { title creator { id } }`;
- `children { title state { type } labels { name } }`;
- `attachments { url }`.

A `Spec:` or `Plan:` document counts only when the app created it (the same rule the
sync tools use). A child counts as a task only when its title matches `MANAGED_TITLE_RE`
(`T<n> · `). Tasks are ordered by `n`.

### 1.4 Entries

| Entry | Status |
|---|---|
| Design | completed once a Spec exists; otherwise inProgress |
| Spec | pending with no Spec; inProgress with a Spec and no Plan; completed once a Plan exists |
| Plan | pending with no Plan; inProgress with a Plan and no task started; completed once any task is started, completed or canceled |
| `T<n> · <name>` | backlog, unstarted or triage → pending; started → inProgress; completed → completed; canceled → canceled. A task with the team's `Blocked` label gets ` (blocked)` appended to its content |
| Pull request | completed when the ticket has a GitHub PR attachment (`GITHUB_PR_RE`); inProgress when tasks exist and all are completed or canceled; otherwise pending |

Limits: at most 95 task entries (the first 95 by `n`, then one `… N more tasks` entry with
status pending), which keeps the plan within Linear's 100. Content is capped at 10,000
characters.

### 1.5 Failures

A failed read or write logs a WARNING (session id and error type, no content) and leaves
the stored plan unchanged. Tool results are never altered. A rebuild for a session in
`error` is still sent; Linear ignores it (§ facts).

## 2. Session title (Q2)

- Router, `created` action, delegation path (not a mention, not a declined task ticket):
  emit `SetTitle(agent_session_id, text)` after the `StartTurn`. The text is
  `f"{identifier} · {title}"`, built from the webhook's `agentSession.issue`. Whitespace
  runs (newlines included) collapse to one space, and the result is cut to 255
  characters (`…` as the last character when cut). With no title in the payload, no
  `SetTitle` is emitted.
- The adapter queues it on the ack writer. It never blocks or fails the turn, and a
  failure logs a WARNING.
- `sessions_open`: when the plugin itself **creates** a new session on a delegated
  ticket, it sets the same title once. A reused existing session is left alone.
- The title is never written again, so a human rename sticks.
- `LinearClient.update_session` gains `summary: str | None`.

## 3. PR link (Q3)

### 3.1 `linear_attach`

After a successful `url` attach whose URL matches `GITHUB_PR_RE`, inside a Linear
session:

- the turn's agent session gets `addedExternalUrls: [{label: "Pull request", url}]`;
- the plan rebuild (§1.2) is triggered.

A failure of the link write logs a WARNING, and the attach result stays `ok: true`.
`ALREADY_LINKED` also adds the link: it is idempotent, and the agent may be attaching
again because the session lacks it.

### 3.2 Attachment webhook

A `create` (not an echo) whose `url` matches `GITHUB_PR_RE`, on a delegated ticket:

- the ticket's newest delegation session gets the same `addedExternalUrls`;
- if that session is a superpowers session, its plan is rebuilt.

The existing `AddContext` decision still goes to the agent. Access rules are unchanged:
a denied actor gets neither the link nor the context.

## 4. `continue` on commentary (Q4)

- In `Outbound.send`, a send that `_classify` marks as `thought` and that resolved
  `via == "reply_to_message_id"` is agent commentary. It is now posted as
  `renderer.response(body)` with `signal="continue"`. It is not recorded in `responded`,
  so the turn's final reply is still its first real response.
- Gateway status lines (Working…, Still working…, the stuck warning, the queued ack,
  exec-approval fallback text) never resolve via `reply_to_message_id`. They stay
  ephemeral thoughts.
- Commentary is held back while a select is pending (`_suppressed` covers it as it covers
  thoughts), and is dropped once the turn has its final (today's I1 rule).
- Turn-end fallback: when the final was deduplicated against commentary,
  `turn_finished` still posts the last commentary as a plain response. That repeats the
  text once, but the turn must end on a response without `continue`.
- `renderer.ActivityWriter.post` already takes `signal`; the commentary path passes it
  through `_post`.

## 5. Dismissal and stop (Q5)

### 5.1 Dismissal

- Router: an `AgentSessionEvent` whose action is not `created` or `prompted`, or any
  such event whose `agentSession.dismissedAt` is set, becomes
  `Interrupt(sid, dismissed=True)`. A `prompted` event with `dismissedAt` set
  interrupts instead of starting a turn.
- Unhandled actions are logged at WARNING: the action, plus the sorted top-level keys of
  `agentSession` and `agentActivity`. No content is logged. This shows what Linear
  really sends on the live test.
- `Interrupt.dismissed` (default `False`): the adapter drops the session's pending
  questions and calls `turns.interrupt(sid, dismissed=True)`. That drops the queue and
  stops the in-flight run as today, but posts no "Stopped." response, neither from the
  idle path (`turns.py` today) nor from `Outbound._answer_stopped` after the gateway's
  stop. A `dismissed` set on `Outbound`, keyed by agent session, suppresses both. The
  stopped turn is still marked answered, so no fallback or error activity follows.
- A dismissal that removes the delegate also arrives as the delegate-removed Issue
  update (§5.2). Both paths may run; the second finds nothing in flight or queued.

### 5.2 Un-delegation

`_delegate_change` (old == app, new != app) emits `Interrupt` only for the issue's
sessions that have a turn in flight or queued (`TurnEngine.has_work(sid)`). Old, finished
sessions get nothing. Today every one of them gets "Stopped.". The decision list is still
built in the router; the adapter checks the engine when it handles the decision, because
the router doesn't see the engine. Concretely: `Interrupt(sid, only_if_busy=True)`, and
the adapter skips it when `not turns.has_work(sid)`.

### 5.3 Stop paths (tests only, unless a test finds a bug)

Each path gets one test, and each test asserts exactly one final (non-`continue`)
response on the stopped session and no later activity:

1. A handed-off run: `/stop` reaches the gateway, which completes the turn → "Stopped.".
2. A handed-off run the gateway never completes: the STOP_SETTLE_S net → "Stopped.".
3. A turn still preparing (not handed off) → "Stopped.".
4. An idle session (nothing in flight or queued) → "Stopped.".
5. A stop while a question is pending → the question is dropped first, then "Stopped.",
   and no re-post follows.
6. A stop in thread B while thread A runs in the shared ticket session → B's queue is
   dropped and B gets "Stopped."; A keeps running.
7. A stop that races the turn's own final response → exactly one response (the final),
   no second "Stopped." (`stop_skipped`).
8. A dismissal (§5.1) → no response at all.

## 6. Select options over 256 characters

- `Outbound._elicit` (clarify only; approval options are fixed and short): if any choice
  is longer than `OPTION_VALUE_MAX = 256` characters, every option becomes
  `f"{i}. {choice}"` cut to 256 characters (with `…`). For consistency the whole set is
  numbered, not just the long ones. The elicitation body gets the full choices appended
  as a numbered list.
- The control row keeps the full choices. Answer resolution maps a value equal to one of
  the short options back to its full choice before resolving the clarify. That covers
  the re-post too, because it calls `_elicit` with the same row.
- A shortened set that collides (two identical short values) is impossible by
  construction, since the number prefix differs.

## 7. Docs and skill

- README behaviour table: title, plan, PR link, commentary and dismissal rows, one or
  two sentences each.
- Plugin skill (`manage-superpowers`): no new instruction is needed (the plan is
  automatic). Remove nothing. Check that the 150-line cap still holds.
- `linear-agent-sessions` (neo profile skill): a note that commentary shows as replies,
  added after deploy and restart.

## 8. Testing

- Unit: the plan builder from fixtures (every row of §1.4, the 95-task cut, Blocked,
  documents a human created ignored); the superpowers mark (store round trip, todo
  suppression, the rebuild trigger set); title (delegation `created` only, cut and
  whitespace, sessions_open new session only); PR (attach and webhook, ALREADY_LINKED,
  link failure keeps `ok`); continue (commentary → response+continue, status lines stay
  thoughts, held while a select is pending, fallback still plain); dismissal and stop
  (§5.3); options (long set numbered, body lists the full choices, answer maps back,
  re-post identical).
- Suite and `hermes plugins validate .` green. Baseline: 1877 passed.

### 8.1 Live test (before any PR), test project

1. Delegate a fresh "Build with hermes." ticket to Neo. The session title becomes
   `RET-x · <title>`. After the brainstorm loads the skill, the plan shows Design
   in progress.
2. In that session, sync a tiny spec and plan, move one task: the plan follows. Attach a
   PR URL: the session shows "Pull request" and the plan's PR entry completes.
3. A turn with commentary: the commentary shows as replies, and the session stays
   active until the final.
4. Dismiss the delegation session: no "Stopped.", the run ends, and gateway.log shows
   whatever session action arrived. Un-delegate a ticket with old finished sessions: no
   "Stopped." on them.
5. @mention Neo on another ticket, then dismiss that session. Record what arrives.
6. A clarify with a 300-character option renders as a select, and the answer maps back.

## 9. Verify during implementation

- Commentary: confirm in Hermes (`gateway/run_turn.py` interim assistant messages) that
  commentary sends carry `reply_to_message_id` and gateway status sends don't, so
  `via == "reply_to_message_id"` is the right discriminator.
- `skill_view` hook event: the `name` argument shape for plugin skills (`linear:…`).
- How a select answer arrives (`prompted` body = option value) for the §6 mapping.

## Out of scope

Sessions without an issue (RET-309), documents (RET-310), files and initiatives (RET-311).
Auto-detecting PRs opened outside `linear_attach` (tool-output scanning).
