# Documents: every container, nested pages, document comments Implementation Plan

Linear: RET-310

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Documents in every app-writable container (issue, project, team, cycle, release, nested page), and humans' comments, mentions, edits, renames and deletes on routed documents reaching the ticket's "Since your last turn" digest, with a fixed ack reply to document @mentions and `linear_comment` replies in document threads.

**Architecture:** Two new router paths (`Comment` without an issue → `_document_comment`; new `Document` handler) produce `AddContext` items of `kind="document"` for the R1 targets, plus a new `DocReply` decision the adapter posts. `ContextItem`/`pending_context` gain `document` and `ref`; `digest.py` renders them. `linear_document` gains four container args and a richer `get`; `linear_comment` accepts a document `id` with `reply_to`.

**Tech Stack:** Python 3.11+, SQLite (stdlib), aiohttp-based `LinearClient` (GraphQL), pytest.

**Spec:** `docs/superpowers/specs/2026-12-16-documents-design.md`

## Global Constraints

- Public Hermes plugin API only; no Hermes core changes; `hermes plugins validate .` must not gain private core imports.
- Nothing changes for issue comments, project comments (`Ignore("comment not on an issue")` stays for a comment with neither `issueId` nor `documentContentId`), project events, agent sessions or `AppUserNotification` (still `_log_only`).
- R1 targets: the document's issue if that ticket's `mode == "delegated"`, then the `created_documents` owner if delegated; de-duplicated, in that order.
- Ack texts, verbatim: `Noted. <IDs joined with ", "> picks this up on its next turn.` (one target), `… pick this up on its next turn.` (two or more), `I work from tickets: delegate one to me or @mention me on an issue.` (no target). Only for mention comments from an allowed actor.
- Digest prefix `[Document "<title>"] `; line forms exactly as spec §3's table; `comment`/`reply`/`mention` never collapse; `edited`/`title` collapse per `(issue_id, kind, field, document)`.
- `linear_document create`: at most one non-null of `issue`, `project`, `team`, `cycle`, `release`, `parent`; `team`/`cycle`/`release` always approval targets; `parent` in scope iff `_in_scope(parent)`. No initiative/workspace/personal create. `update` unchanged.
- `linear_comment` on a document: `reply_to` required, `edit_marker` refused, posts `commentCreate{documentContentId, parentId, body}`.
- Implementers edit with `write_file`/`patch` only (no shell heredocs, `python -c`, `sed -i`); run tests with `.venv/bin/pytest -q` in `/home/hermes/git/hermes-linear/.worktrees/ret310`. Baseline: 2105 passed.
- Commit messages carry the task's sub-ticket ID.

## Review Focus

1. A Comment webhook whose payload embeds no document and whose lookup fails (deleted doc, network error) must be an `Ignore`, never an exception out of `route()` — test in Task 3.
2. An autosave burst of `Document` updates by a human, interleaved with the app's own sync writes (echoes), must yield exactly one `Edited` line per document — test in Task 4 (echo between two human updates).
3. A mention comment from a denied human must produce neither context nor an ack (no reply to strangers) — test in Task 3.
4. A bare UUID that is an issue in another team (out of scope) given to `linear_comment` with a document comment `reply_to` must resolve as the issue and refuse `COMMENT_NOT_ON_ISSUE`, not silently fall through to a document — test in Task 6.
5. `linear_document get` on a document whose container is an initiative must succeed (no `initiative:read` scope) — test in Task 5 with a fake client raising `FORBIDDEN` on the initiative read.

---

### Task 1: Store, ContextItem and digest for document items — RET-341

**Files:**
- Modify: `hermes_linear/models.py` (`ContextItem`), `hermes_linear/store.py` (DDL, `Store.__init__` column adds, `add_context`, `pending_context*` reads, new `document_owner`), `hermes_linear/digest.py`
- Test: `tests/test_store.py`, `tests/test_digest.py`

**Interfaces:**
- Produces: `ContextItem(..., project=None, document: str | None = None, ref: str | None = None)`; `Store.document_owner(document_id: str) -> str | None` (the `owner_issue_id` in `created_documents`); digest renders `kind="document"` items.

- [ ] **Step 1: Failing tests.** `test_store.py`: `test_pending_context_round_trips_document_and_ref` (add an item with `document="Spec: X"`, `ref="c1 on abc123"`, read it back equal); `test_pending_context_adds_document_columns_to_old_db` — build the `pending_context` DDL from `git show origin/main:hermes_linear/store.py` verbatim in a fresh sqlite file with two real rows, open `Store` twice, assert old rows read with `document is None and ref is None` and `PRAGMA table_info(pending_context)` lists both columns once; `test_document_owner` (recorded → owner id; unknown → `None`). `test_digest.py`: one test per line form of spec §3 (e.g. `- [Document "Spec: X"] Comment on "the para": "why?" (Mike; reply_to c1 on abc123)`, without `on "…"` when `old is None`, `Reply: "…"`, `@mention on "…": "…"`, `Edited (Mike)`, `Title: A → B (Mike)`, `New document (Mike)`, `Deleted (Mike)`); `test_document_edits_collapse_per_document` (3 edits of doc A + 1 of doc B → two lines, latest actor); `test_document_comments_never_collapse`.
- [ ] **Step 2: Run** `.venv/bin/pytest -q tests/test_store.py tests/test_digest.py` — the new tests FAIL (unexpected keyword `document`).
- [ ] **Step 3: Implement.** Add the two fields (default `None`) to `ContextItem`; nullable `document TEXT`, `ref TEXT` in the `pending_context` DDL and the `PRAGMA table_info` + `ALTER TABLE … ADD COLUMN` guard in `Store.__init__` (pattern of `_CONTROL_COLUMNS`; no `user_version` bump); insert/read both columns. In `digest.py`: group key gains `it.document`; `_never_collapses` true for `kind="document"` with field in `comment|reply|mention`; `_render` handles `kind="document"` per the table (actor suffix `(<actor>; reply_to <ref>)` when `ref` is set).
- [ ] **Step 4: Run** the two files, then the full suite — all PASS.
- [ ] **Step 5: Commit** `feat: document items in pending context and digest (<sub-ticket ID>)`.

### Task 2: LinearClient document and comment calls — RET-342

**Files:**
- Modify: `hermes_linear/linear_client.py`, `tests/fake_workspace.py` (fake copies of every new/changed method), and any fake client in `tests/test_adapter_inbound.py` that copies a changed method
- Test: `tests/test_linear_client.py`, `tests/test_fake_workspace.py`

**Interfaces:**
- Produces:
  - `comment_document(comment_id: str) -> dict | None` → `{id, title, url, slug_id, content_id, issue_id, identifier}` of the comment's document (`None`: not found, or not a document comment).
  - `comment_create_on_document(content_id: str, body: str, parent_id: str) -> str` (comment id).
  - `comment_get` result gains `document_content_id: str | None`.
  - `document_get` result gains `slug_id`, `content_id`, `container: {kind, id, name} | None`, `parent: {id, title} | None`, `pages: [{id, title}]` (first 50, via `documents(filter:{parentDocument:{id:{eq}}})`); `issue`/`project` keep their shapes. `container.kind` ∈ `issue, project, team, cycle, release, initiative, workspace, personal`; `initiative` is read in a separate best-effort query whose `FORBIDDEN` yields `{kind: "initiative", id: None, name: None}` only if the main query's `initiative { id }` is absent — select `initiative { id }` only in the best-effort query, never in `QUERY_DOCUMENT_GET`.
  - `documents_in(kind: str, id: str) -> list[dict]` (`[{id, title, url, creator_id}]`, kinds `issue|project|team|cycle|release|parent`); `documents_on` stays as a thin wrapper for its callers.
  - `document_create(title, content, *, issue_id=None, project_id=None, team_id=None, cycle_id=None, release_id=None, parent_id=None) -> {id, url}` — exactly one id or `ValueError`.
  - `releases() -> list[dict]` (`[{id, name}]`, first 250).
- [ ] **Step 1: Failing tests** in `test_linear_client.py` using the existing recorded-transport pattern: query text and variables for each call; `document_get` container mapping for each kind; best-effort initiative read swallowing `FORBIDDEN`; `document_create` refusing zero or two ids; `comment_document` returning `None` for an issue comment. Matching fake behaviour tests in `test_fake_workspace.py`.
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement** the calls (new `QUERY_*`/`MUTATION_*` constants next to the existing document ones).
- [ ] **Step 4: Probe the new queries live (read-only).** Write a scratch script (not `python -c`) that imports the worktree's `QUERY_*` constants and runs each through `/home/hermes/.hermes/profiles/neo/skills/software-development/hermes-linear-dev/scripts/linear-query.py` with real ids: comment `123f37b1-deed-42af-bd9e-edd9d7844e55`, documents `4d3986b1-fc0b-42a9-99d7-bc5a7db39ede` (issue doc), `f8398335-d6a3-42fc-8842-713cee405052` (project doc with one page), `1d040aa4-daa3-45b2-a732-8d2d130477a8` (team doc). Record results in the report. No mutations.
- [ ] **Step 5: Run** the suite — PASS. **Commit** `feat: client calls for document containers, pages and document comments (<sub-ticket ID>)`.

### Task 3: Router — document comments, mention ack — RET-343

**Files:**
- Modify: `hermes_linear/router.py` (`RouterContext.document_of`, `_comment` branch, `_document_comment`, `document_targets`), `hermes_linear/models.py` (`DocReply`), `hermes_linear/adapter.py` (build `document_of` on `self._client.comment_document`; handle `DocReply`)
- Test: `tests/test_router_context.py`, `tests/test_adapter_inbound.py`

**Interfaces:**
- Consumes: Task 1 `ContextItem.document/ref`, `Store.document_owner`; Task 2 `comment_document`, `comment_create_on_document`.
- Produces: `DocReply(content_id: str, parent_id: str, text: str)` (frozen dataclass, in the `Decision` union); `RouterContext.document_of: Callable[[str], Awaitable[dict | None]] | None = None` (last field, keyword); `document_targets(store: Store, doc_id: str, issue_id: str | None) -> list[str]` (module-level, used by Task 4).

- [ ] **Step 1: Failing tests** (`test_router_context.py`), payloads modelled on spec §Facts (comment `af26788f` body `@neo \`what do you think?\``, `quotedText`, `documentContentId`, no `issueId`):
  - target matrix: doc on a delegated ticket → one item for it; recorded owner only (doc on another, non-delegated issue) → owner; both same → one; both different → two in R1 order; neither → `Ignore("document not routed")` and no context;
  - fields: `kind="document"`, `field` = `comment`/`reply`/`mention`, `old` = quoted snippet or `None`, `document` = title, `ref = "<comment id> on <slug id>"`;
  - document from the payload's `documentContent.document` (no lookup call made) vs from `document_of`; `document_of` returning `None` or raising → `Ignore("document comment: document unknown")` (Review Focus 1);
  - echo (app's comment) → `Ignore("echo")`; denied human mention → `Ignore("denied actor")`, no `DocReply` (Review Focus 3);
  - mention ack: one target → `DocReply(content_id, <own id>, "Noted. RET-1 picks this up on its next turn.")`; reply mention → `parent_id` = its `parentId`; two targets → `"Noted. RET-1, RET-2 pick this up on its next turn."`; none → the "I work from tickets…" text; a plain comment → no `DocReply`;
  - a project comment (no `issueId`, no `documentContentId`) → still `Ignore("comment not on an issue")`.
  - `test_adapter_inbound.py`: a `DocReply` decision calls `comment_create_on_document(content_id, text, parent_id)` once; a raised `LinearError` is logged at WARNING and nothing else breaks; the first document-comment payload logs once at INFO in full (capped at `PAYLOAD_LOG_CAP`), a second logs one INFO summary line.
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement.** In `_comment`, before the `not issue_id` Ignore: `documentContentId` set and no issue → `return await _document_comment(event, ctx)`. Identifiers for the ack come from `store.ticket(id).identifier` (fall back to the doc's `identifier` for the issue target). First-payload flag: module-level set keyed by profile-independent shape name (`"document_comment"`), as RET-309 did for chats.
- [ ] **Step 4: Run** the suite — PASS. **Commit** `feat: route document comments to the digest and ack mentions (<sub-ticket ID>)`.

### Task 4: Router — Document webhook — RET-344

**Files:**
- Modify: `hermes_linear/router.py` (`_document`, `_HANDLERS["Document"]` echo-filtered)
- Test: `tests/test_router_context.py`

**Interfaces:**
- Consumes: Task 3 `document_targets`; Task 1 fields.

- [ ] **Step 1: Failing tests:** `update` with `updatedFrom.content` → `field="edited"`, `new=None`; `contentData` likewise; `title` → `field="title"`, old/new; `trashed` false→true and `archivedAt` null→set → `deleted`; `remove` → `deleted`; `create` by a human with `issueId` of a delegated ticket → `new`; an update with only `sortOrder`/`icon`/`color`/`subDocumentSortOrder`/`updatedAt` → `Ignore("no meaningful document change")`; echo → `Ignore("echo")`; denied actor; R1 targets via payload `id` + `issueId` (recorded owner on a project doc); Review Focus 2: human edit, app echo, human edit, human edit → after folding the stored items, `digest.fold` yields one `Edited` line for that document. First `Document` payload logged once at INFO in full.
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement** `_document(event, ctx)` per spec §2.
- [ ] **Step 4: Run** the suite — PASS. **Commit** `feat: document edits, renames and deletes reach the digest (<sub-ticket ID>)`.

### Task 5: `linear_document` — containers, pages, richer `get` — RET-345

**Files:**
- Modify: `hermes_linear/tools_document.py`, `hermes_linear/directory.py` (kind `releases`: fetch `c.releases()`, miss `RELEASE_NOT_FOUND`, candidate keys `("id", "name")`), `hermes_linear/tool_approval.py` (`FIELD_TYPES["linear_document"]` gains `team`, `cycle`, `release`, `parent` as `"string"`), `hermes_linear/skills/manage-superpowers/SKILL.md` (the `linear_document` bullet names the new args; keep ≤150 lines with an equal cut)
- Test: `tests/test_tools_document.py`, `tests/test_tool_approval.py` (the existing schema-sync test covers the map), `tests/test_directory.py`

**Interfaces:**
- Consumes: Task 2 `document_get` shape, `documents_in`, `document_create` kwargs, `releases`.

- [ ] **Step 1: Failing tests:** per container arg — resolution (`team` key/name/UUID, `cycle` number/name in the session ticket's team, `release` name/UUID, `parent` UUID/slug/URL), miss codes with `candidates` (`TEAM_NOT_FOUND`, `CYCLE_NOT_FOUND`, `RELEASE_NOT_FOUND`, `DOCUMENT_NOT_FOUND`); two container args → `BAD_ARGS`; a null second arg is fine; `cycle` in a treeless context → `BAD_ARGS`; scope: `team`/`cycle`/`release` record a target (`- team "RET"`, `- cycle "<name or number>"`, `- release "<name>"`) and write nothing on the first pass; `parent` created by this ticket or on an in-scope issue → no approval, page recorded in `created_documents`; other `parent` → `- document "<title>"` target; `ALREADY_EXISTS` per container and per parent; `get` returns `container`, `parent`, `pages` (Review Focus 5: initiative container with the fake raising `FORBIDDEN` → `ok: true`, `container.kind == "initiative"`, `name is None`); reserved `Spec:`/`Plan:` titles still `BAD_ARGS`; `update` unchanged. Gate e2e: raw args with the new fields give the same digest before and after real `coerce_tool_args` (extend the existing parametrised e2e in `tests/test_tool_approval_e2e.py`).
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement** per spec §4; update the tool schema description (one sentence per action; still names `ALREADY_EXISTS`, `DOCUMENT_NOT_FOUND`, the reserved prefixes).
- [ ] **Step 4: Run** the suite and `hermes plugins validate .` — PASS / no new private imports. **Commit** `feat: linear_document on teams, cycles, releases and as nested pages (<sub-ticket ID>)`.

### Task 6: `linear_comment` in document threads — RET-346

**Files:**
- Modify: `hermes_linear/agent_tools.py` (`_parse_comment`, `_comment`, new `_document_thread`), the `linear_comment` schema description, `hermes_linear/skills/manage-superpowers/SKILL.md` (the `linear_comment` bullet; equal cut)
- Test: `tests/test_agent_tools_gate.py` or the file holding the existing `linear_comment` reply tests (grep `reply_to` in `tests/`)

**Interfaces:**
- Consumes: Task 2 `comment_get.document_content_id`, `document_get.content_id`, `comment_create_on_document`; `tools_document.doc_ref`, `tools_document._in_scope`, `tools_document._document_target`.

- [ ] **Step 1: Failing tests:** `id` as a document URL / slug with `reply_to` on that document → posts `comment_create_on_document(content_id, body, thread_root)`; result `{ok, comment_id, url, thread_id, document_id}`; `reply_to` on another document or on an issue → `BAD_ARGS`; no `reply_to` → `BAD_ARGS`; `edit_marker` → `BAD_ARGS`; `resolve: true` resolves the thread root; a bare UUID that is an issue → issue path (Review Focus 4: out-of-scope issue + document comment `reply_to` → the issue path's refusal, no document fallback); a bare UUID that is no issue but a document → document path; neither → the existing not-found code; scope: a document created by this ticket → no approval; otherwise `- document "<title>"` target, nothing written on the first pass; outside a Linear session → target and the origin footer on the body.
- [ ] **Step 2: Run** — FAIL.
- [ ] **Step 3: Implement** per spec §5. Issue-first resolution: try `_writable`-style issue lookup only for its not-found code; any other refusal from the issue path stands.
- [ ] **Step 4: Run** the suite — PASS. **Commit** `feat: linear_comment replies in document threads (<sub-ticket ID>)`.

### Task 7: README and docs — RET-347

**Files:**
- Modify: `README.md` (worktree path `/home/hermes/git/hermes-linear/.worktrees/ret310/README.md`), `hermes_linear/skills/manage-superpowers/SKILL.md` (Spec review gate line: comments on the `Spec:`/`Plan:` documents arrive in the digest; gate answers still go in the ticket thread)
- Test: existing README/skill tests (`grep -l README.md tests/*.py`; `test_skill_body_is_a_short_overlay_naming_every_tool`)

- [ ] **Step 1:** Grep `README.md` and the skill for every sentence the feature falsifies: "Comments on documents", "issue or project" next to documents, the webhook category list, the `linear_document`/`linear_comment` rows, "doesn't reach". List them in the report.
- [ ] **Step 2:** Edit per spec §6: setup step 5 adds **Documents** plus the one-line reason Inbox notifications stays off; behaviour-table row; tools-table rows one sentence each plus a short linked `### Documents` section; the limitations line replaced. Mike's README style: one plain sentence then a few bullets; no paragraph-long cells; check anchors resolve. Check every new sentence against the code of Tasks 1–6.
- [ ] **Step 3: Run** the suite and `hermes plugins validate .` — PASS. **Commit** `docs: documents in every container and document activity in the digest (<sub-ticket ID>)`.
