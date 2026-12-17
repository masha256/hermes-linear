# Documents: every container, nested pages, and document comments reaching the session — design

Linear: RET-310

Status: approved in the RET-310 thread (Q1–Q5 and design sections 1–3), 2026-12-16.
Sub-project C, third in build order, of the RET-296 umbrella (Linear Workbench). Research:
the `Research: Linear Workbench` document on RET-296.

## Goal

Linear documents (relaunched 2026-12-03) work fully with the app:

- the agent reads, creates and edits documents in every container an app can write to (issue,
  project, team, cycle, release) and as nested pages;
- what humans do on a delegated ticket's documents, or on documents the agent created (inline
  comments, replies, @mentions of the app, edits, renames, deletes), reaches that ticket's
  "Since your last turn" digest;
- an @mention of the app in a document comment gets a short reply in that thread instead of
  silence, and the agent can answer in the thread with `linear_comment`.

Constraints: public Hermes plugin API only, no core changes. Nothing changes for issue comments,
project events, agent sessions or `AppUserNotification`.

## Decisions

| # | Question | Decision |
|---|---|---|
| Q1 | Which webhooks carry document activity | **B.** The `Comment` data-change webhook (category *Comments*, already ticked) for comments, replies and mentions; the `Document` data-change webhook (category *Documents*, a new tick) for edits. *Inbox notifications* stays off: it would deliver each comment twice. |
| Q2 | Which session an event goes to | **R1.** The delegated ticket the document sits on, plus the session ticket recorded as the document's creator in `created_documents` (if delegated), de-duplicated. Anything else is dropped with a log line. |
| Q3 | A document @mention of the app | **M-A.** Flagged context in the routed tickets' digests, plus one fixed reply in the comment's thread. `linear_comment` can reply in a document thread. No turn is started. |
| Q4 | Containers for `linear_document` | **D1.** Team, cycle, release and nested pages (`parent`). Initiative documents move to D (RET-311) with the `initiative:*` scopes; workspace documents are refused to apps by Linear. Cycle and release are unit-tested only unless a cycle or release exists for the live test. |
| Q5 | Where `Spec:` / `Plan:` live | **S1.** Unchanged: on the session ticket. |
| — | Guidance document links | Moved to D (RET-311), which reads guidance on every turn. |
| S1 | Router → digest, mention ack | §1–§3 as written. |
| S2 | Tools | §4–§5 as written. |
| S3 | Setup, docs, tests, live test | §6–§8 as written. |

## Facts measured before the design (2026-12-16)

Probe artifacts (test project): ticket RET-340, document "Probe doc on an issue"
(`4d3986b1-fc0b-42a9-99d7-bc5a7db39ede`, content id `e99e5230-53b2-46b6-b2ed-7f218b77996a`),
document "RET-310 probe doc on a project" (`f8398335-…`), a team document "RET-310 probe: team"
(`1d040aa4-…`), a nested page "RET-310 probe: parent page" (`cbc4db62-…`) and the app's probe
reply comment `205b67ee-…`.

What Linear does when a human acts on a document the app created:

| Human action | Webhook to Neo (categories as ticked) | Notification in Neo's inbox | Agent session |
|---|---|---|---|
| inline comment (`af26788f`, body `@neo …`) | one delivery: a `Comment` webhook | `documentCommentMention` | none |
| reply in that thread (`123f37b1`) | one delivery: a `Comment` webhook | `documentNewComment` (app is subscribed) | none |
| @mention typed in the body | — (the editor offers no person/agent pick; it stays the text `@neo`) | none | none |
| content edit | none (*Documents* not ticked) | none | none |

- Neo's ticked categories: Comments, Issues, Issue attachments, Projects, Project updates, Agent
  session events. Not ticked: Documents, Inbox notifications. So each comment's single delivery
  was the `Comment` webhook: the Comments category carries document comments.
- A document comment has `issueId: null`, `documentContentId` set, `quotedText` = the selected
  text on a top-level inline comment (null on a reply), `parentId` on a reply. Its stored body
  keeps a mention as plain `@neo`, which the router's existing `@handle` match recognises.
- `comment(id){ documentContent{ document{ id title issue{ id identifier } project{ id } } } }`
  reaches the document in one query.
- Linear subscribes the app to every document it creates (`documentSubscribed` notifications).
- `commentCreate` with only `parentId` is refused ("Exactly one of … documentContentId … must be
  defined"); with `documentContentId` + `parentId` it posts a reply in the document thread
  (probe comment `205b67ee`).
- No `agentSessionCreate*` mutation takes a document: sessions attach only to issues/comments.
- `documentCreate` as the app: `teamId` works; `parentDocumentId` works and the page inherits the
  parent's container (`project` reads back set on the page); combining a container with a
  `parentDocumentId` of another container is `INPUT_ERROR` "A page must be in the same project,
  initiative, team, issue, release, or cycle as its parent"; `parentOrganizationId` (workspace
  document) is `FORBIDDEN` "Only workspace members can create workspace documents".
- Reading initiatives is `FORBIDDEN` without `initiative:read`; the plugin requests `read, write,
  app:mentionable, app:assignable`.
- RET has no cycles; the workspace has no releases. `DocumentFilter` has `team`, `cycle`,
  `release`, `parentDocument`, `isWorkspaceLevel`, so per-container duplicate checks and page
  listings are one `documents(filter:)` query each.

## 1. Document comments (`router._comment`)

A `Comment` `create` with no issue id and a `documentContentId` goes to a new
`_document_comment(event, ctx)` instead of `Ignore("comment not on an issue")`. A comment with
neither (a project comment) keeps that Ignore. The handler stays behind `_echo_filtered`, so the
app's own comments (the ack included) are dropped as echoes.

1. **Document.** Taken from the payload when it carries `documentContent.document` (`id`, `title`,
   `issue`); otherwise from a new optional `RouterContext.document_of(comment_id)` callable
   (built by the adapter on `LinearClient.comment_document(comment_id)`, the query in Facts),
   returning `{id, title, url, slug_id, content_id, issue_id, identifier}` or `None`. `None` (or no
   callable) → `Ignore("document comment: document unknown")`.
2. **Actor.** Same rules as an issue comment: `botActor` or an allowed human (`_human_actor_id`,
   `ctx.allowed`). A denied actor → `Ignore("denied actor")`; nothing is queued and no ack is posted.
3. **Targets (R1, §3).** None → no context.
4. **Context.** One `ContextItem` per target: `kind="document"`, `field` = `mention` (body passes
   `_mentions_app`), else `reply` (has `parentId`), else `comment`; `new` = `_snippet(body)`;
   `old` = `quotedText` (snippet) or `None`; `document` = the title; `ref` = `"<comment id> on
   <slug id>"` (the reply handle of §5).
5. **Mention ack (M-A).** A mention comment from an allowed actor also yields one
   `DocReply(content_id, parent_id, text)` decision: `parent_id` = the comment's `parentId` or,
   for a top-level comment, its own id. Text:
   - targets: `Noted. <IDs joined with ", "> picks this up on its next turn.` (plural "pick" for
     two or more);
   - no target: `I work from tickets: delegate one to me or @mention me on an issue.`
   The adapter posts it with `LinearClient.comment_create_on_document(content_id, body,
   parent_id)` (`commentCreate{documentContentId, parentId, body}`), best effort: a failure is
   logged at WARNING and changes nothing else. Webhook de-duplication (`seen_webhooks`) makes it
   one ack per comment.

## 2. Document events (`Document` webhook)

New handler `_document`, echo-filtered, registered as `"Document"` in `_HANDLERS`.

- `create`: a document a human made on a delegated ticket → `field="new"`, `new` = title.
- `update`: only these keys of `updatedFrom` count; every other key (`sortOrder`, `icon`,
  `color`, `subDocumentSortOrder`, `updatedAt`, …) is ignored, and an update with none of them is
  `Ignore("no meaningful document change")`:
  - `content` or `contentData` → `field="edited"` (no value: `new=None`);
  - `title` → `field="title"`, `old` = previous, `new` = current;
  - `trashed` becoming true or `archivedAt` set → `field="deleted"`.
- `remove` → `field="deleted"`.
- Targets come from the payload's own `id` and `issueId` (§3); actor rules as §1.2 via
  `_context_allowed`. `document` = the payload's title.

## 3. Targets, context and the digest

**Targets (R1).** `document_targets(store, doc_id, issue_id) -> list[str]`, in order:
`issue_id` if `store.ticket(issue_id).mode == "delegated"`, then `store.document_owner(doc_id)`
(new: the `owner_issue_id` of `created_documents`) if that ticket is delegated; de-duplicated.
A nested page needs no parent walk: Linear keeps a page in its parent's container (Facts).

**Store.** `ContextItem` gains `document: str | None = None` and `ref: str | None = None`;
`pending_context` gains the nullable columns `document` and `ref` via `ALTER TABLE … ADD COLUMN`
when absent (checked with `PRAGMA table_info`, so a second open is a no-op; no table rebuild).
Reads fill them; old rows read as `None`.

**Digest (`digest.py`).** An item with `kind="document"` renders with the prefix
`[Document "<title>"] ` (title flattened):

| field | line |
|---|---|
| comment | `- [Document "T"] Comment on "quoted": "body" (Mike; reply_to <ref>)` — without `on "quoted"` when `old` is None |
| reply | `- [Document "T"] Reply: "body" (Mike; reply_to <ref>)` |
| mention | `- [Document "T"] @mention on "quoted": "body" (Mike; reply_to <ref>)` |
| edited | `- [Document "T"] Edited (Mike)` |
| title | `- [Document "T"] Title: old → new (Mike)` |
| new | `- [Document "T"] New document (Mike)` |
| deleted | `- [Document "T"] Deleted (Mike)` |

`comment`, `reply` and `mention` never collapse (like issue comments). `edited` and `title`
collapse per `(issue_id, kind, field, document)`, so an autosave burst is one line; the grouping
key gains `document`. Quotes use the existing `QUOTE_MAX`.

**Pending-context cap** (`Store._enforce_cap`, rulings R2 and R13 during implementation): its
merge step groups by `(kind, field, project, document)`, so two documents' rows never merge, and
it skips document `comment` / `reply` / `mention` rows entirely (merging them would put one
comment's quote on another's body). Those rows are only dropped oldest-first when the merge step
alone can't get under the cap. The digest's own length cap is unchanged.

**Mention ack** (ruling R7): only a mention from an allowed human gets the ack; a bot's mention
is context only, so two agents can't reply to each other in a loop.

## 4. `linear_document`

**`create`** gains `team` (key, name or UUID), `cycle` (number, name or UUID), `release` (name or
UUID) and `parent` (document UUID, slug id or `linear.app/<ws>/document/` URL, via `doc_ref`).
At most one of `issue`, `project`, `team`, `cycle`, `release`, `parent` (non-null) → else
`BAD_ARGS`. None → the session ticket (as now; `BAD_ARGS` with no tree).

| arg | resolution | scope | duplicate check |
|---|---|---|---|
| `issue` | as today (`_writable`) | as today | issue's documents |
| `project` | as today | always a target | project's documents |
| `team` | `directory` `teams` | always a target (`- team "<key>"`) | `documents(filter:{team})` |
| `cycle` | `directory` `cycles` in the session ticket's team (treeless: `BAD_ARGS`) | always a target (`- cycle "<name or number>"`) | `documents(filter:{cycle})` |
| `release` | new directory kind `releases` (`releases` query, match name or id; miss `RELEASE_NOT_FOUND` + `candidates`) | always a target (`- release "<name>"`) | `documents(filter:{release})` |
| `parent` | `document_get(doc_ref)`; miss `DOCUMENT_NOT_FOUND` | in scope iff `_in_scope(parent)` (§4 update rule); else a target `- document "<title>"` | `documents(filter:{parentDocument})` |

`cycle` takes no team argument of its own (at most one container arg): it resolves in the session
ticket's team. A created document is recorded in `created_documents` for the session ticket, as
today, whatever its container. The `- <kind> "<name>"` target lines use the existing
`ctx.gate.record_target`.

**`get`** keeps every current field and adds:
- `container`: `{kind, name}` with `kind` one of `issue`, `project`, `team`, `cycle`, `release`,
  `initiative`, `workspace`, `personal` (name: identifier for an issue, key for a team, number or
  name for a cycle; `initiative` name only if readable, else `null`), or `null` when Linear
  returns no container (pages carry their parent's, so this is not expected);
- `parent`: `{id, title}` or `null`;
- `pages`: `[{id, title}]`, the first 50 child pages.
Initiative fields are read in a way that tolerates `FORBIDDEN` (§9): `get` never fails because of
the missing initiative scope.

**`update`** is unchanged: title/content only, no moves, no trashing. Scope (`_in_scope`): created
by this ticket, or its issue passes `check_write_scope`. A page's container equals its parent's,
so a page under the session ticket's `Spec:` is in scope through its issue.

**Not offered:** initiative, workspace and personal containers on `create` (schema says so).

## 5. `linear_comment` in a document thread

- `id` may name a document (UUID, slug id or document URL) when `reply_to` is given. Resolution
  of `id`: a document URL or a slug id → the document; an issue identifier → the issue; a bare
  UUID → the issue if it exists, else the document. Neither → the existing not-found refusal.
- For a document: `reply_to` is required (`BAD_ARGS` without it; inline comments need a
  selection the API can't express). `edit_marker` → `BAD_ARGS`. The tool reads the comment with
  `comment_get` (gains `document_content_id`); it must be on this document's content
  (`document.documentContentId`), else `BAD_ARGS`. The thread root is the comment's parent or the
  comment itself, as for issues. It posts `commentCreate{documentContentId, parentId, body}`;
  `resolve: true` resolves the thread as for issues.
- Scope: the `_in_scope` rule of `linear_document update`; out of scope → approval target
  `- document "<title>"`. Outside a Linear session / in a chat: always a target, as for
  `linear_document update`.
- Result: `{ok, comment_id, url, thread_id, document_id}` (`resolved` with `resolve`).
- No origin footer change: a document reply written from outside a Linear session carries the
  existing `Filed by <profile> via <platform>` line like issue comments do.

**Gate plumbing.** The new `linear_document` args (`team`, `cycle`, `release`, `parent`) are
plain `"string"` properties in `TOOL_SCHEMAS`, like the existing `issue` / `project`, and go into `tool_approval`'s per-tool field map; an e2e test checks the
pre-hook digest on raw args equals the handler's on real `coerce_tool_args` output.

**Plugin skill.** `hermes_linear/skills/manage-superpowers/SKILL.md` (150-line cap): the tool
list names the new `linear_document` args and `linear_comment`'s document replies; "comments on
documents don't reach the session" in the Spec review gate becomes "comments on the Spec:/Plan:
documents arrive in the digest; answers to the gate still go in the ticket thread". Equal cuts
elsewhere keep it at the cap.

## 6. Setup and docs

- README "Create the Linear app" step 5: add **Documents** to the ticked categories, with one
  line: *Inbox notifications* stays off because every document comment would arrive twice.
- README behaviour table: a row "Someone comments on, edits or @mentions the agent in a document"
  → it reaches the next turn's digest; a mention gets a short reply (Linear can't open a session
  there).
- README tools table: `linear_document` "Read, create or edit a Linear document on an issue,
  project, team, cycle or release, or as a nested page." `linear_comment` mentions document
  threads. Detail in a short linked `### Documents` section.
- README limitations: replace "Comments on documents, and edits made to them in Linear, don't
  reach the session" with: document activity reaches only the delegated ticket the document is
  on and the ticket whose agent created it; a document @mention gets a reply, not a session; the
  document body can't @mention an agent; initiative documents need D.
- Every new sentence is checked against the code (README style rule: one plain sentence then a
  few bullets; no paragraph-long cells).

## 7. Testing

- **Router:** replayed payloads modelled on the probe comments (§Facts): document comment,
  reply, mention; with and without `documentContent.document` in the payload (lookup path);
  the R1 target matrix (doc on a delegated ticket / recorded creator only / both, the same
  ticket / both, different tickets / neither); echo; denied actor (no context, no ack); mention
  ack text for one, two and zero targets; a project comment still `Ignore`d. `Document` events:
  edit burst → one digest line, title change, create on a delegated ticket, trash, remove,
  non-meaningful update ignored, echo.
- **Store:** a migration test that builds the CURRENT `pending_context` DDL verbatim (from `git
  show origin/main:hermes_linear/store.py`) with real rows, opens it twice, and reads old rows
  with `document`/`ref` `None`.
- **Digest:** each line form of §3, collapse per document, no collapse of comments.
- **Tools:** every container arg (resolution, miss codes, at-most-one rule), scope and approval
  per container, duplicate check per container and per parent, page recorded in
  `created_documents`, `get` shape (container kinds, parent, pages, initiative `FORBIDDEN`
  tolerated); `linear_comment` document reply happy path, mismatched comment, issue comment
  given with a document `id`, missing `reply_to`, `edit_marker`, bare-UUID fallback, scope and
  approval, `resolve`.
- **Gate:** digest equality through real `coerce_tool_args` for the new args.
- Baseline before the change: 2105 passed. The suite and `hermes plugins validate .` stay green.

### 7.1 Live test (after the final review, before the PR)

In the test project, on a fresh delegated checklist ticket:

1. Mike ticks **Documents** for Neo and Raymond (the live plugin is shared) and restarts.
2. The agent creates a nested page under its own document (no approval) and a team document
   (one Allow once). Mike comments on, replies to, @mentions Neo in, edits and renames the
   agent's documents. The next turn's digest has each line (verified in neo `state.db`), and the
   mention got its ack reply.
3. A mention on a document that routes nowhere gets the "I work from tickets" reply.
4. The agent answers in a document thread with `linear_comment` (`reply_to`).
5. Cycle and release documents: unit tests only unless Mike creates a cycle or release.

Cleanup afterwards: trash RET-340, the two probe documents, the team document, the nested page,
the probe reply comment and every live-test artifact.

**Result (2026-12-17, live build `21f42cc`, ticket RET-348): passed.**

- **Agent's own documents:** the nested page was created without approval. The team document asked Allow once and was created. `get` reported container, parent and pages.
- **Digest:** one line each for the comment, reply, mention, edits (collapsed per document) and rename reached RET-348's digest. That includes activity on the team document, which routes to RET-348 as the ticket that created it. Every row was the human actor's; none came from Neo's own writes. The first `Document` payload carries a top-level `actor`.
- **Mention replies:** each mention got exactly one ack. A mention on a document no ticket owns got the "I work from tickets" reply and nothing reached RET-348. No agent session opened.
- **Thread replies:** `linear_comment` replied in a document thread and resolved it.
- **Cleanup:** all probe and test documents are trashed, as is RET-340.
- **Observed:** a new inline comment is also delivered as a `Document` update (Linear adds the comment mark to the content). The digest therefore shows an extra `Edited` line next to a comment. This is harmless, and any further edits collapse into that line.
- **Not exercised live:** trash detection (cleanup ran as the app, which is echo-filtered) and cycle/release documents. Both are covered by unit tests.

## 8. Logging

- The first `Comment` without an issue and the first `Document` event per process are logged at
  INFO in full (capped at `PAYLOAD_LOG_CAP`), like RET-309's first chat payload, so a wrong field
  guess shows up at the live test. Later ones log one INFO line: document id, action, targets.
- A `DocReply` failure logs at WARNING with the error code only.

## 9. Verify during implementation

- The `Comment` webhook payload for a document comment: whether `documentContent` (and its
  `document`) is embedded. The lookup path covers both; the test fixtures use the logged shape.
- The `Document` webhook payload: the `updatedFrom` keys of an edit (`content` vs
  `contentData`/`documentContentId`) and of a trash. The handler accepts the listed keys; the
  first logged payload confirms them at the live test.
- `get` with an initiative field selected: a `FORBIDDEN` on that field must not fail the read
  (select `initiative` in a separate best-effort query, or omit it and report kind `initiative`
  only when `initiative` id is visible).
- `releases` query shape and name matching (no releases exist; build from the schema).

## Out of scope

- Initiative documents and the `initiative:*` scopes (D, RET-311).
- Resolving document links in agent guidance (D, RET-311).
- Starting a turn from a document @mention (M-B); Inbox notifications.
- Moving, trashing or deleting documents; workspace and personal documents.
- Keeping `Spec:` / `Plan:` as project documents (S1).
