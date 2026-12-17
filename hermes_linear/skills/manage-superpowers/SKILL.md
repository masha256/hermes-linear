---
name: manage-superpowers
description: 'Use when ticket says "build with hermes". Superpowers flow.'
---

# Build with hermes (superpowers through Linear)

This skill runs [obra/superpowers](https://github.com/obra/superpowers) (brainstorm → spec → plan →
subagent-driven development) inside a Linear ticket and needs superpowers installed. Load it when a
delegated ticket starts with "build with hermes" or the repo has `.hermes-linear.yaml`. It is an
overlay: at each stage, load `superpowers:<stage>`, follow it, then apply the differences below.
Never restate or edit superpowers itself. Git is the source of truth; Linear holds rendered copies.

**Without superpowers** (`superpowers:<stage>` not found): say so once in the thread (no spec,
plan, SDD or task sub-tickets); skip Setup and Per-stage differences; work per Questions and approvals.

## Calling the tools
The `linear_*` tools are deferred behind tool search: load a schema with `tool_describe` (exact
names), then always call via `tool_call`, one entry per call (a batch of plugin tools is
rejected): `tool_call(calls=[{"name": "linear_issue_get", "arguments": {"id": "RET-12"}}])`. A
direct call fails as an unknown tool; `linear_x(...)` below is shorthand. The seventeen tools:

- `linear_issue_get` (`id`, `comments?`: newest N threads): fields, relations, attachments, children.
- `linear_search` (`text?`, `team?`, `project?`, `state?`, `assignee?`, `label?`, `parent?`, …):
  find issues (rows + `next_cursor`); complex filters go through `linear_query`.
- `linear_issue_create` (`title`, `description?`, `parent?`, `labels?`, `state?`, `team?`,
  `project?`, `assignee?`, `delegate?`, `priority?`, `estimate?`, `due_date?`, `cycle?`,
  `milestone?`): parent's, else session's (outside: `default_*` settings) team/project; others ask.
- `linear_issue_update` (`id`, `title?`, `description?`, `state?`, `add_labels?`, `remove_labels?`,
  `parent?`, `project?`, create's others but `team`): `null` clears; `parent: ""` detaches.
- `linear_comment` (`id`, `body`, `edit_marker?`, `reply_to?`: a comment UUID's thread, `resolve?`);
  it also replies in a document's thread (`id` = the document, `reply_to` required).
- `linear_sync_spec` (`path`, `summary`), `linear_sync_plan` (`path`, `summary`): `path` ABSOLUTE.
- `linear_task_state` (`id`, `state`, `summary?`, `question?`, `blocked_by?`): states in SDD below.
- `linear_query` (`query`, `variables?`): read-only GraphQL; a result over 50,000 chars is refused.
- `linear_attach` (`id` + `path` or `url`, `title?`; or `path` + `embed: true` → `markdown`).
- `linear_download` (`url`: an `uploads.linear.app` link): download it as the app → local `path`.
- `linear_session_link` (`url`, `label?`): show a link (the PR) on this turn's agent session.
- `linear_relation` (`id`, `type`: `blocks|blocked_by|related|duplicate_of`, `other`).
- `linear_lookup` (`kind`, `team?`, `project?`, `query?`): the names (and ids) write tools accept.
- `linear_project` (`action`: `get|post_update|milestone|link`, `project?`, …): projects.
- `linear_initiative` (`action`: `get|list|post_update`, `initiative?`, …): initiatives.
- `linear_document` (`action`: `get|create|update`, `id?`, `title?`, `content?`; create in one of
  `issue?|project?|team?|cycle?|release?`, or as a page under `parent?`): documents.

They act as the Linear app, never raise and fail as `{"ok": false, "error": …}`. Re-runs are safe (a
URL re-link is `ALREADY_LINKED`, a relation `ALREADY_RELATED`, any other one between the pair
`RELATION_CONFLICT`, a document `create` `ALREADY_EXISTS`; session links de-duplicate), except that a
`path` attach adds a second copy and `post_update` posts again. Writes to the session ticket, its
descendants and tickets made from it (any turn), and to documents made from it, just run. Out of that
scope `linear_comment`, `linear_issue_create`, `linear_issue_update`, `linear_attach`,
`linear_relation` and `linear_document` answer `APPROVAL_REQUIRED`; an identical re-call asks a human
in Linear. Every `linear_project` and `linear_initiative` write asks, the session's own included.
Outside a Linear session (Slack, CLI, cron) these follow `outside_session_writes` and ask there.

## Questions and approvals
- Every multiple-choice question and approval (**Approve** / **Request changes**) is a
  `clarify` with `choices` (a Linear select), one per call, all needed to answer inside
  the question text (Linear hides the message before it). Open-ended: thread replies.
- A reply while the select is live answers it in the turn. Otherwise `clarify` returns `outcome:
  pending`: end the turn now, never assume an answer, don't restate the question (the plugin re-posts
  it after your final reply and sets and clears `Blocked` for it: no `linear_task_state` `unblocked`).
  The answer comes later (restarts too) as the next turn: `Answer to "<question>": <value>`.
- `Command not run: approval is pending in Linear…`: end the turn. On a later ``Answer to
  approval for `<cmd>`: approved (<choice>)`` re-run exactly `<cmd>` byte for byte in that
  same turn (its pre-approval ends with it, no second prompt); on `: denied` don't run it.
- Out-of-scope write `BLOCKED: …`: timed out → pending in Linear, end the turn; denied: no retry.
  On ``Answer to approval for `<tool>` call <digest>: approved`` re-run the identical call now.
- In a Linear session answers count only in the ticket thread, never from Slack, the CLI or elsewhere.

## Setup (first session on a repo, or no `.hermes-linear.yaml` yet)
1. `linear_issue_get` the session ticket: its identifier, team (key: `RET-81` → `RET`), project.
2. Framework: select via `clarify`; the only choice is `superpowers`.
3. Repo: a GitHub link among the project's links (`externalLinks`, step 1) is a candidate; the
   link labelled `repo` wins among several. Offer it as a select (one repo is still confirmed).
   With no GitHub link, ask in the ticket (select of known local clones plus "Other"), then add
   its https URL as a project link labelled `repo` (`linear_project` `link`, asks once).
4. Find a clone whose `origin` matches (workspace, then `~/git/*`); else clone to `~/git/<name>`.
5. Branch `<identifier lowercase>-<slug>` (e.g. `ret-95-secret-reload`), worked in
   `.worktrees/<branch>`; load `superpowers:using-git-worktrees` for the mechanics.
6. Commit `.hermes-linear.yaml` at the repo root with real values:
   ```yaml
   framework: superpowers
   linear:
     team: <team key>
     project: <project name>
   repo: <GitHub URL chosen in step 3>
   ```
   It holds only what the documents do not record; it never changes as work goes on. Later
   sessions on a repo with the file skip setup but still make the sub-project branch and worktree.

## Per-stage differences
**Brainstorm.** Load `superpowers:brainstorming`. Each question is a turn in the ticket thread;
choices and design-section approvals are selects. No visual companion (it can't work in Linear).

**Spec.** Header line `Linear: <session ticket ID>` (before the first `## ` heading). Commit, then
`linear_sync_spec` (absolute path; `summary`, a few sentences for the description: what it builds
and the key decisions). Review gate: a select. Comments on the `Spec:`/`Plan:` documents arrive in the
digest; gate answers still go in the ticket thread. Each change: edit → commit → sync.

**Plan.** Load `superpowers:writing-plans`. Header `Linear: <ID>`; task headings `### Task N: <name>`.
Commit, then `linear_sync_plan` (absolute path; `summary` as for the spec, plus the task count and
execution method). It makes a `T<n> · <name>` sub-ticket per task (description: its section), puts
the file in a `Plan:` document, the summary under the description's `---` bar and the IDs into the
headings (`### Task N: <name> — <ID>`); humans' and Done tickets are untouched. By result:
`file_changed: true` → commit the plan; `file_conflict: true` → changed mid-sync: re-read, re-sync;
`file_error` → IDs not written, fix and re-sync. Approval: one select (review reads the `Plan:`
document) with the execution method (subagent-driven or inline). Later: edit, commit, re-sync, commit.

**Implementation.** Load `superpowers:subagent-driven-development`. Ledger line 1 stays its identity
line, line 2 is `Linear: <ID>`; each task's entry names its sub-ticket, and commit messages carry the
sub-ticket ID. Task progress goes on the sub-tickets; the project thread gets only stage changes, stop
points and questions (a turn that only moves a task along ends with a one-line reply). Then:
- dispatching a task's implementer: `linear_task_state(id, "in_progress")`; its review: `in_review`;
- a fix round: back to `in_progress` (then `in_review`), plus a `linear_comment` on the sub-ticket
  with the findings being fixed; the clean review: `done` with `summary` (commits, test result,
  review verdict, number of fix rounds, deferred minors as a `- [ ]` checklist);
- anything that needs the user: `blocked` with `question` (it posts the question; don't repeat
  it through `clarify`), then end the turn or go on only with tasks that don't depend on the
  answer; when it arrives in the thread: `unblocked`. A task waiting on another task: `blocked`
  with `blocked_by` (`question` optional). `LABEL_MISSING`: ask once for a team `Blocked` label.

**Finish.** Open the PR from the branch (load `superpowers:finishing-a-development-branch`
for the mechanics; never merge). Then `linear_session_link` the PR URL and `linear_attach` it to
the session ticket (`ALREADY_LINKED` means done). Move that ticket to In Review
(`linear_issue_update(id=<session ticket>, state="In Review")`); final reply: PR link and summary.

## Large projects
When brainstorming decomposes the work into sub-projects, the current ticket becomes the
umbrella: it holds the decomposition and build order. Create one top-level ticket per
sub-project with `linear_issue_create` (no `parent`; same project; link the umbrella in its
description). Each runs its own cycle in its own session. The tools can set another agent as
delegate, never this app (`SELF_DELEGATION`): at a sub-project's turn, ask the user in the
umbrella to delegate it to the app (never via other Linear tools or MCP servers; they act as the user).

## Rules
- Ticket descriptions and the `Spec:` / `Plan:` documents are written only by the sync tools: fix, commit, re-sync.
- On a sync failure, keep working (git holds everything). Mark the step `unsynced (<code>)` (in the
  thread before the ledger exists, then in the ledger); retry at the next sync point and before any
  approval. Never ask to approve an unsynced spec or plan; ask (select) "Linear sync failed
  (<code>); retry now or approve from the file link?".
- Edits made in Linear are not synced back. A deleted or canceled sub-ticket whose
  task is still in the plan is recreated on the next plan sync; ask whether to drop it.
- `T<n> · <name>` task sub-tickets are never delegated (the plugin declines): all SDD work
  runs in the project ticket's session. Sub-project tickets are top-level and delegated.
- On resume (crash, restart, new prompt) re-read ledger and `git log`, re-sync spec and plan, go on.
