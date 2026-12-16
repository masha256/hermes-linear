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
| Q5 | Dismissal and stop | (a) Detect dismissal and stop it like Stop, with one "Stopped." (ruling R20; was: interrupt, and post no "Stopped."); log unhandled session actions at WARNING. (b) Un-delegation stops only sessions with a turn running or queued. (c) One test per stop path. |
| S1+ | Select options longer than 256 characters (found in this thread) | A separate task in this ticket: numbered short values, full choices in the body, and the answer maps back to the full choice. |

Rulings during implementation (each amends or settles the section named; the original
wording is kept in parentheses there):

| Ruling | Section | Decision |
|---|---|---|
| R2 | §6 | The re-post body also lists the full choices when values were shortened. |
| R3 | §1.4 | The `Blocked` label is matched case-insensitively. |
| R4 | §1.3, §1.5 | `presentation_snapshot` raises `LinearError` `NOT_FOUND` for a missing issue, so a failed read never builds a fresh plan over a real one. |
| R5 | §2 | The title write waits for the turn's ack (bounded) and is bounded itself; it never goes through the ack writer. |
| R6 | §1.1, §1.2, §3.1 | A successful sync tool or task-state call also marks the session (a PR attach did too, until R16). |
| R7 | §1.2 | The plan snapshot read is bounded at 30 s; a queue reset clears the pending flag. |
| R8 | §1.1 | A `skill_view` counts only when its result has `success: true`. |
| R9 | §3.1 | An attach also links the attached issue's build session when that isn't the turn's session. |
| R10 | §3.1 | A different ticket's superpowers build gets its own rebuild request. |
| R11 | §4 | Commentary = `_interim_send` and resolved via `reply_to_message_id`. |
| R13 | §5.1 | **Withdrawn by R20** (no dismissed flag any more). Was: a new turn clears the dismissed flag. |
| R14 | §5.1 | Another session action interrupts only with `dismissedAt` set (replaces "any other action"). Amended by R20: that interrupt is a plain stop, answered with one "Stopped.". |
| R15 | §5.1 | **Withdrawn by R20** (nothing is dropped). Was: no activities (replies, thoughts, actions, errors, questions) are posted to a dismissed session until a new turn; title, checklist and link updates still go out. |
| R16 | §1.1, §1.2, §3.1 | A PR attach never marks a session; it rebuilds only sessions already marked (amends R6 for the attach). |
| R17 | §5.1 | A `created`/`prompted` event on a session whose `dismissedAt` is set still interrupts (no turn), and logs one WARNING with the sid and action, no content. Amended by R20: a `prompted` stop signal is exempt (it takes the Stop path), and the interrupt is a plain stop. |
| R19 | §5.2 | **Withdrawn by R20** (its silent stop left live sessions stuck in `stopping`). Was: un-delegation is Linear's dismissal (live test: delegate removal sets `dismissedAt`, sends only the issue update). A busy session stops as dismissed, with no "Stopped." reply. The §5.1 dismissal-event path stays as a fallback. |
| R18 | §1.2 | Linear clears a session's plan when a human prompts it (live test, RET-321), so every turn on a superpowers session requests a rebuild. A failed request logs one WARNING and never fails the turn. |
| R20 | §5.1, §5.2, §5.3 | Live test 2026-12-16 (§9): a dismissed busy session stops exactly like a Stop press, with one "Stopped." and nothing after it, because Linear holds it in `stopping` until the agent posts. The silent-dismissal machinery is removed (`Interrupt.dismissed`, `Outbound.dismissed`/`drop_dismissed`, `turns.interrupt(dismissed=)`). A `prompted` stop signal takes the Stop path even with `dismissedAt` set. Un-delegation still stops only busy sessions. ~~A session stopped once is not answered again until its next turn (double stop).~~ Replaced by R21. |
| R21 | §5.1, §5.2, §5.3, §9 | Linear's stop signal gets the reply (amended after the live test of 2026-12-16; replaces R20's double-stop mark). Un-delegation's interrupt is quiet (`Interrupt.quiet`): it stops a busy turn and posts nothing, because a "Stopped." posted before Linear's stop signal does not end `stopping`. The stop signal clears the quiet state and is answered as a normal Stop: busy → the gateway's stop completion answers once; idle → the idle path answers once. A new turn clears the quiet state. |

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
  `manage-superpowers`). The existing tool hook (`Outbound.tool_event`, phase `finish`)
  sees that call. It counts only when the status is not an error AND the result JSON has
  `success: true`, because Hermes's `skill_view` reports a missing skill as
  `{"success": false}` with no error status (amended during implementation, ruling R8;
  was: "result not an error").
- A successful `linear_sync_spec`, `linear_sync_plan` or `linear_task_state` call also
  marks the turn's session before its rebuild. These tools exist only in that flow, so
  the derived plan and the todo suppression stay consistent (amended during
  implementation, ruling R6; was: only the skill load marks).
- A PR attach (§3.1) never marks a session: `linear_attach` is a general tool, and an
  ordinary coding ticket keeps its todo plan (ruling R16, which amends R6 for the attach;
  was: a PR attach also marks the turn's session). The PR attachment webhook (§3.2) never
  marks a session either.
- The new store table `superpowers_sessions(agent_session_id PRIMARY KEY, issue_id, at)`
  records it, so the mark survives restarts and reconnects.
- For a superpowers session, `tool_event` skips the todo-tool plan write. All other
  sessions keep today's todo plan.

### 1.2 When it is rebuilt

The plan is rebuilt after each of these, when it succeeds (the result JSON has `ok: true`
for the `linear_*` tools):

- the skill load above;
- `linear_sync_spec`, `linear_sync_plan` and `linear_task_state` (each also marks the
  session, §1.1, ruling R6);
- `linear_attach` with a GitHub PR URL (§3.1), for sessions already marked only; it
  never marks one (ruling R16; was: also marks the session, ruling R6);
- a PR attachment webhook (§3.2), when the target session is a superpowers session;
- the start of every turn on a superpowers session, because Linear clears a session's
  plan when a human prompts it (found in the live test, ruling R18).

A rebuild targets the turn's agent session, plus the ticket's newest delegation session
when that is a different superpowers session. A sync from an @mention thread then also
updates the build's own checklist. Each target is rebuilt only if it is a superpowers
session; after a sync tool the turn's session always is (ruling R16).

Each rebuild is queued on the existing per-session write queue (`_SessionWrites`), so it
never races the session's activities. A rebuild already queued for a session absorbs any
later request (one pending flag per session): it reads Linear only when it runs. The
snapshot read is bounded by `PLAN_READ_TIMEOUT_S` (30 s), and the pending flag is cleared
when the queue is reset, so a hung read or a disconnect never leaves the queue or the flag
stuck (added during implementation, ruling R7).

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
| `T<n> · <name>` | backlog, unstarted or triage → pending; started → inProgress; completed → completed; canceled → canceled. A task with the team's `Blocked` label gets ` (blocked)` appended to its content. The label name is matched case-insensitively, like `linear_task_state`'s lookup (settled during implementation, ruling R3) |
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
- The adapter spawns the write. It first waits for the turn's ack (shielded, bounded by
  `ACK_TIMEOUT_S`; a slow or failed ack is ignored), then writes the title, itself bounded
  by `ACK_TIMEOUT_S`. It does not go through the ack writer, where one failure would mark
  acks degraded. It never blocks or fails the turn, and a failure logs a WARNING (amended
  during implementation, ruling R5; was: "The adapter queues it on the ack writer.").
- `sessions_open`: when the plugin itself **creates** a new session on a delegated
  ticket, it sets the same title once. A reused existing session is left alone.
- The title is never written again, so a human rename sticks.
- `LinearClient.update_session` gains `summary: str | None`.

## 3. PR link (Q3)

### 3.1 `linear_attach`

After a successful `url` attach whose URL matches `GITHUB_PR_RE`, inside a Linear
session:

- the turn's agent session gets `addedExternalUrls: [{label: "Pull request", url}]`;
- no session is marked. The plan rebuild (§1.2) is requested for the turn's session and
  the ticket's newest delegation session, each only if it is already a superpowers
  session; an unmarked session keeps its todo plan (amended during implementation,
  ruling R16, which amends R6 for the attach; was: that session is marked a superpowers
  session, ruling R6, and the plan rebuild is triggered);
- when the attached issue's newest delegation session (the build) is not the turn's
  session, as for an attach from an @mention thread, the build gets the same link,
  unmarked. The app's own attach comes back only as an echo that the router drops, so
  the webhook path (§3.2) never does this (amended during implementation, ruling R9; was:
  only the turn's agent session gets the link);
- when the attached issue is a different ticket from the turn's, its build session, if it
  is a superpowers session, gets a rebuild request of its own, since §1.2's rebuild only
  covers the turn's ticket (amended during implementation, ruling R10).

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

- In `Outbound.send`, a send that `_classify` marks as `thought`, that carries
  `_interim_send` and that resolved `via == "reply_to_message_id"` is agent commentary.
  It is now posted as `renderer.response(body)` with `signal="continue"`. It is not
  recorded in `responded`, so the turn's final reply is still its first real response.
  A streamed preview (`expect_edits`) also carries `reply_to_message_id` but no
  `_interim_send`, so it stays a thought (amended during implementation, ruling R11; was:
  "a send that `_classify` marks as `thought` and that resolved
  `via == "reply_to_message_id"`").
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

- Router: a `prompted` event whose activity has `signal: "stop"` takes the Stop path
  (`Interrupt(sid)`, one "Stopped.") even when `agentSession.dismissedAt` is set; it is
  checked before the `dismissedAt` rule below. That is what Linear sends when a running
  session is archived or its delegate removed (live test 2026-12-16, §9; ruling R20).
- Router: an `AgentSessionEvent` whose action is not `created` or `prompted` becomes
  `Interrupt(sid)` only when its `agentSession.dismissedAt` is set (ruling R20; was:
  `Interrupt(sid, dismissed=True)`); otherwise it is logged and ignored. A `created` or
  non-stop `prompted` event with `dismissedAt`
  set interrupts instead of starting a turn, and logs one WARNING with the sid and the
  action, no content (ruling R17), so a prompt on a session Linear still marks dismissed
  is stopped, never silently. A self-stop on the app's own presentation writes
  would break every build, and the delegate-removed update (§5.2) still stops delegation
  sessions (amended during implementation, ruling R14; was: "an `AgentSessionEvent`
  whose action is not `created` or `prompted`, or any such event whose
  `agentSession.dismissedAt` is set, becomes `Interrupt(sid, dismissed=True)`").
- Unhandled actions are logged at WARNING: the action, plus the sorted top-level keys of
  `agentSession` and `agentActivity`. No content is logged. This shows what Linear
  really sends on the live test.
- A dismissal stops exactly like a Stop press: the adapter drops the session's pending
  questions and calls `turns.interrupt(sid)`, which drops the queue, stops the in-flight
  run and ends with exactly one "Stopped." and nothing after it. Linear keeps a dismissed
  running session in `stopping` until the agent posts an activity, and that reply moves it
  to `complete` (ruling R20; was: "`Interrupt.dismissed` (default `False`): the adapter
  drops the session's pending questions and calls `turns.interrupt(sid, dismissed=True)`.
  That drops the queue and stops the in-flight run as today, but posts no \"Stopped.\"
  response, neither from the idle path nor from `Outbound._answer_stopped` after the
  gateway's stop. A `dismissed` set on `Outbound`, keyed by agent session, suppresses
  both. While a session is in that set, no activities are posted to it (ruling R15); a
  new turn clears the flag (ruling R13)"). The silent machinery is removed.
- Quiet un-delegation stop (ruling R21; replaces R20's double-stop mark, which was:
  "`TurnEngine.interrupt` marks the session `stopped`; while it is marked and has nothing
  in flight or queued, another stop posts nothing; `TurnEngine.enqueue` clears the mark").
  The mark skipped Linear's stop signal when un-delegation had already answered, and
  Linear leaves `stopping` only on an activity posted AFTER its stop signal (§9), so the
  session stayed stuck. Now:
  - `Interrupt.quiet` (set only by §5.2): the adapter adds the sid to the bounded
    `Outbound.quiet_stop` BEFORE `turns.interrupt(sid, quiet=True)`, unless a non-quiet
    stop of the in-flight turn is already pending (`TurnEngine.loud_stop_pending`; that
    stop keeps its answer). `turns.interrupt` posts nothing on its idle/preparing path,
    and `Outbound._answer_stopped` for a sid in `quiet_stop` marks the turn responded and
    posts nothing, so `turn_finished` posts no fallback or error.
  - Every non-quiet `Interrupt` (Linear's stop signal included) first removes the sid from
    `quiet_stop`, then stops as before: busy (in flight or handed off, not completed) →
    the gateway's stop completion answers once (`_retire_stops`); idle → the idle path
    posts one "Stopped.". So a stop signal that arrives while the quiet stop's completion
    is still pending posts nothing itself; that completion answers once.
  - A new turn on the sid (`_enqueue_turn`) clears `quiet_stop`.
  - Two stop signals in a row: while the turn is still stopping, one "Stopped." in total;
    after it was answered, the second finds the session idle and gets its own "Stopped."
    (at most one per signal).
- A dismissal that removes the delegate also arrives as the delegate-removed Issue
  update (§5.2), about 0.9 s before the stop signal. The update stops the run quietly;
  the stop signal gets the one "Stopped." (R21; was: "Both paths run; the session is
  answered once", R20).

### 5.2 Un-delegation

`_delegate_change` (old == app, new != app) emits `Interrupt` only for the issue's
sessions that have a turn in flight or queued (`TurnEngine.has_work(sid)`). Old, finished
sessions get nothing. Today every one of them gets "Stopped.". The decision list is still
built in the router; the adapter checks the engine when it handles the decision, because
the router doesn't see the engine. Concretely: `Interrupt(sid, only_if_busy=True,
quiet=True)` (ruling R21; was: `Interrupt(sid, only_if_busy=True)`, R20, and before it
`Interrupt(sid, only_if_busy=True, dismissed=True)`), and the adapter skips it
when `not turns.has_work(sid)`.

Removing the delegate is how Linear dismisses sessions: `dismissedAt` is set on the
ticket's sessions within a second of the delegate removal (live test RET-321). The live
test of 2026-12-16 (§9) showed that Linear also sends a `prompted` stop signal for a
running session and keeps it in `stopping` until the agent posts an activity AFTER that
signal. So a busy session stops quietly here, and Linear's stop signal gets the one
"Stopped." through the Stop path (§5.1, ruling R21; was: "a busy session stops like
Stop, with one \"Stopped.\"; the double-stop rule in §5.1 answers the session once", R20,
which posted before the signal and left the session stuck; before that "stops as
dismissed: no \"Stopped.\"", R19). Idle sessions get nothing.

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
8. A dismissal (§5.1: a stop signal with `dismissedAt` set) → exactly one "Stopped.", in
   every state (ruling R20; was: no response at all).
9. Delegate removal and Linear's stop signal on a busy session (R21): the un-delegation
   stops quietly; the stop signal gets exactly one "Stopped.", posted after the signal,
   whether it arrives after the gateway's stop completed or before; the reverse order
   (stop signal, then un-delegation) also gets exactly one. Un-delegation with no stop
   signal → nothing, no fallback or error. Two stop signals → at most one "Stopped." per
   signal (one in total while the turn is still stopping). (Was, R20: "→ exactly one
   \"Stopped.\"" via the double-stop mark.)

## 6. Select options over 256 characters

- `Outbound._elicit` (clarify only; approval options are fixed and short): if any choice
  is longer than `OPTION_VALUE_MAX = 256` characters, every option becomes
  `f"{i}. {choice}"` cut to 256 characters (with `…`). For consistency the whole set is
  numbered, not just the long ones. The elicitation body gets the full choices appended
  as a numbered list. The re-post's one-line pointer body gets the same list, since the
  pointer alone would leave only the cut options visible (amended during implementation,
  ruling R2; was: the list on the original elicitation only).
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
4. Dismiss the delegation session while it runs: one "Stopped.", the run ends and the
   session reaches `complete` (ruling R20; was: no "Stopped.", the run ends), and
   gateway.log shows whatever session action arrived. Un-delegate a ticket with old
   finished sessions: no "Stopped." on them.
5. @mention Neo on another ticket, then dismiss that session. Record what arrives.
6. A clarify with a 300-character option renders as a select, and the answer maps back.

## 9. Verified during implementation

(This section listed three items to verify; their results follow.)

- Commentary (Task 6 Step 0, Hermes `a428f5344f`, probe through the real gateway code):
  commentary sends carry `reply_to_message_id` and `_interim_send`; on Linear, no gateway
  status send (stuck warning, background review, approval text) carries
  `reply_to_message_id` (Feishu status sends do), in
  ticket chats and mention threads alike. The discriminator is both markers plus
  `via == "reply_to_message_id"` (§4, ruling R11). Recorded in
  `docs/hermes-integration-notes.md` Q1.
- `skill_view` hook event: the args are `{name}` (`linear:manage-superpowers` for the
  plugin skill, matched by suffix), and the result is JSON with `success` (§1.1, ruling R8).
- Select answers arrive as the chosen option's value in the `prompted` body, which the §6
  mapping relies on. The live test (§8.1 step 6) confirms the exact echo.
- Dismissal (live test 2026-12-16, Linear production; ruling R20): archiving a running
  session in the UI, and removing the app as the issue's delegate while a turn runs, do
  the same things. Linear sets the session's `dismissedAt` and sends an
  `AgentSessionEvent` `action: "prompted"` whose `agentActivity` has `signal: "stop"`
  and body "stop", with `agentSession.dismissedAt` set. Linear then keeps the session in
  status `stopping` (no `endedAt`) until the agent posts an activity; a plain response
  "Stopped." moves it to `complete`. Delegate removal also sends the Issue update webhook
  (delegate removed), which reaches `_delegate_change` about 0.5 s before the stop
  prompt. The silent stop (R13, R15, R19) left both live sessions stuck in `stopping`.
- Event order on delegate removal (live test 2026-12-16, Linear production; ruling R21):
  t=0 the Issue update (delegate removed); about t+0.5 s the plugin's un-delegation
  `Interrupt` reaches the gateway `/stop`, and under R20 its "Stopped." was posted around
  then; about t+0.9 s Linear's own `AgentSessionEvent` `prompted` with `signal: "stop"`
  (body "stop", `dismissedAt` set) arrives, and Linear puts the session into `stopping`.
  Linear leaves `stopping` only when the agent posts an activity AFTER that stop signal;
  a "Stopped." posted before it does not count. R20's double-stop mark then skipped the
  signal (idle and marked), so the session stayed stuck. Hence R21: un-delegation stops
  quietly and the stop signal gets the reply.

## Out of scope

Sessions without an issue (RET-309), documents (RET-310), files and initiatives (RET-311).
Auto-detecting PRs opened outside `linear_attach` (tool-output scanning).
