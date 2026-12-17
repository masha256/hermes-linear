# Session prompt files, guidance on every turn, and initiatives Implementation Plan

Linear: RET-311

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Files and images on agent-session messages reach the turn as Hermes media, `linear_download` fetches any Linear upload, workspace/team guidance reaches every turn through a `pre_llm_call` hook, and `linear_initiative` reads initiatives and posts (approval-gated) initiative updates.

**Architecture:** A new `uploads` module parses upload markup (pure) and fetches through a new `LinearClient.fetch_upload` (bearer to the upload host only, no redirects, Hermes's capped reader), then caches with Hermes's `cache_media_bytes_async`. The router attaches parsed uploads and guidance to its decisions; the turn engine downloads at hand-off and fills `MessageEvent.media_*`. Guidance lives in a new store table and a new hook reads it synchronously. Initiatives follow `tools_project`'s pattern (own module, self-registering, `get`/`list` ungated, `post_update` gated and always asking).

**Tech Stack:** Python 3.11+, aiohttp, sqlite3, pytest (+ `tests/fake_linear.py` HTTP fake, `tests/fake_workspace.py` behavioural fake), Hermes public plugin API (`gateway.platforms.base`, `gateway.platforms.event`, `gateway.session_context`).

**Spec:** `docs/superpowers/specs/2026-12-16-files-guidance-initiatives-design.md`

## Global Constraints

- Public Hermes plugin API only; no Hermes core changes. `requires_hermes` stays `>=0.23.3`.
- The app token is sent only to `https://uploads.linear.app` (and the GraphQL/OAuth endpoints as today); redirects are never followed with it; it never appears in logs or tool results.
- `UPLOAD_HOST = "uploads.linear.app"`; `MAX_TURN_UPLOADS = 10`; `UPLOAD_TIMEOUT_S = 60`; `GUIDANCE_MAX = 8_000`; initiative update/description cut at `4_000`; `list` cap `50`; `get` updates default `3`, max `20`.
- Scopes: `read,write,app:mentionable,app:assignable,initiative:read,initiative:write` (setup CLI's display form uses `", "`).
- Every initiative update asks for approval (target line `- initiative "<name>"`), the session's own initiative included.
- Failure line copy: `[Linear file "<name>" not downloaded: <reason>]` and `[<n> more Linear files not downloaded: at most 10 per message]`.
- Guidance block copy (exact): opening `<linear-guidance>`, line `Guidance configured in Linear for this agent. Team guidance outranks workspace guidance.`, sections `## Team: <name>` / `## Workspace`, closing `</linear-guidance>`, truncation marker `[guidance truncated]`.
- Tests: `.venv/bin/pytest -q` green after every task; `hermes plugins validate .` passes at the end. Baseline: 2304 passed.

## Review Focus

- A signed `?signature=` URL expired by the time a queued turn runs → fetch uses the unsigned URL with the bearer token, so it still works (T1 test `test_fetch_drops_signature_and_sends_bearer`).
- An upload URL whose host merely ends with or contains `uploads.linear.app` (`evil.com/uploads.linear.app/…`, `uploads.linear.app.evil.com`, `https://user@uploads.linear.app`, `:8443`) → rejected, token never sent (T1 `test_is_upload_url_rejects_lookalikes`).
- The same file pasted twice in one message, or the image also linked as Markdown → downloaded once (T1 `test_find_dedupes_by_unsigned_url`).
- An issue description full of screenshots on a delegation → none auto-downloaded; only the `<user-request>` part is scanned (T2 `test_created_delegation_scans_request_not_issue`).
- Guidance whose team rule is empty or a payload with `guidance: null` → no empty `## Team:` section; `null` clears like `[]` (T4 `test_guidance_null_clears`, T5 `test_block_skips_empty_rules`).

---

### Task 1: Upload parsing and fetching — RET-349

**Files:**
- Create: `hermes_linear/uploads.py`
- Modify: `hermes_linear/linear_client.py` (constructor arg `upload_base`, method `fetch_upload`)
- Test: `tests/test_uploads.py`, `tests/fake_linear.py` (a `GET /uploads/{tail:.*}` route)

**Interfaces:**
- Produces:
  - `UPLOAD_HOST = "uploads.linear.app"`, `MAX_TURN_UPLOADS = 10`, `UPLOAD_TIMEOUT_S = 60` in `uploads.py`.
  - `@dataclass(frozen=True) class Upload: url: str; name: str | None = None; size: int | None = None; mime: str | None = None` (`url` unsigned, no query/fragment).
  - `@dataclass(frozen=True) class Fetched: path: str; name: str; mime: str; size: int`
  - `class UploadError(Exception)` with `.code` in `{"BAD_URL","TOO_LARGE","DOWNLOAD_FAILED","UNSUPPORTED"}` and `.reason` (human text for the failure line, e.g. `"too large (300 MB > 128 MB)"`, `"HTTP 404"`, `"timed out"`, `"unsupported file type"`).
  - `is_upload_url(url: str) -> bool`; `unsigned(url: str) -> str`.
  - `find(text: str) -> list[Upload]` (spec §1.1 markup forms; de-dup by `url`, first occurrence order).
  - `strip_elements(text: str, *names: str) -> str` (removes `<name …>…</name>` elements, DOTALL; used with `"issue", "guidance"`).
  - `async fetch(client, upload: Upload) -> Fetched` (raises `UploadError`).
  - `LinearClient(..., upload_base: str = "https://uploads.linear.app")`; `async LinearClient.fetch_upload(url: str) -> tuple[bytes, str | None, str | None]` → `(data, content_type_without_params, filename_from_content_disposition)`; raises `UploadError`.

- [ ] **Step 1: Write failing parser tests** in `tests/test_uploads.py`:
  - `test_find_linear_image`: text with `<linear-image>{"type":"image","attrs":{"src":"https://uploads.linear.app/o/a/b?signature=x","title":"Shot.jpg"}}</linear-image>` → `[Upload(url="https://uploads.linear.app/o/a/b", name="Shot.jpg")]`; also with `quality="preview"` attribute.
  - `test_find_linear_embed_file`: the spec's PDF embed (`href` signed, `name`, `size` 3425496, `mimetype` `application/pdf`) → `Upload(url=<unsigned>, name="Highlife Collection 2023 Owner's Manual.pdf", size=3425496, mime="application/pdf")`.
  - `test_find_skips_unfinished_and_malformed`: `uploadState":"uploading"` skipped; `<linear-image>{not json</linear-image>` skipped; no exception.
  - `test_find_markdown_links`: `[notes.txt](https://uploads.linear.app/o/c/d)` and `![](https://uploads.linear.app/o/e/f)` → two uploads, names `"notes.txt"` and `None`.
  - `test_find_dedupes_by_unsigned_url`: same file as embed (signed) and markdown (unsigned) → one `Upload`, the embed's (first).
  - `test_is_upload_url_rejects_lookalikes`: True for `https://uploads.linear.app/x`; False for `http://uploads.linear.app/x`, `https://uploads.linear.app.evil.com/x`, `https://evil.com/uploads.linear.app/x`, `https://u@uploads.linear.app/x`, `https://uploads.linear.app:8443/x`, `""`, `"ftp://uploads.linear.app/x"`. `find` ignores non-upload hosts.
  - `test_strip_elements`: removes `<issue identifier="X">…multi-line…</issue>` and `<guidance>…</guidance>`, leaves `<user-request>` intact.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_uploads.py -q` → FAIL (module missing).
- [ ] **Step 3: Implement the parser half of `uploads.py`.** Regexes: `<linear-image\b[^>]*>(.*?)</linear-image>`, `<linear-embed\b[^>]*node-type="file"[^>]*>(.*?)</linear-embed>`, markdown `!?\[([^\]]*)\]\((https://uploads\.linear\.app/[^)\s]+)\)`; `is_upload_url` via `urllib.parse.urlsplit` (`scheme == "https"`, `hostname == UPLOAD_HOST`, `port is None`, no `username`/`password`). Image name falls back to `None` (the fetch fills it).
- [ ] **Step 4: Run** → parser tests PASS.
- [ ] **Step 5: Write failing fetch tests** (FakeLinear gains `uploads: dict[str, Resp | tuple[bytes, dict]]` served at `GET /uploads/{tail}` recording a `Call`; the client is built with `upload_base=f"{fake.url}/uploads"`; `cache_media_bytes_async` is monkeypatched in `uploads` to write into `tmp_path` and return an object with `path, mime, kind, display_name`):
  - `test_fetch_drops_signature_and_sends_bearer`: `fetch(client, Upload(url="https://uploads.linear.app/o/a/b"))` hits `/uploads/o/a/b` with no query and `Authorization: Bearer tok-1`; returns `Fetched(name=<content-disposition filename*>, mime="application/pdf", size=len(data))`.
  - `test_fetch_renews_once_on_401`: first GET 401, second 200 → one extra token call; two 401s → `UploadError("DOWNLOAD_FAILED")`, reason `"HTTP 401"`.
  - `test_fetch_never_follows_redirects`: 302 with `Location: https://evil.example/` → `DOWNLOAD_FAILED`, reason `"HTTP 302"`, exactly one upload call.
  - `test_fetch_size_precheck`: `Upload(size=200)` with `get_inbound_media_max_bytes` monkeypatched to `100` → `TOO_LARGE`, no HTTP call; reason contains `"200"` and `"100"`.
  - `test_fetch_cap_during_read`: no declared size, body 300 bytes, cap 100 → `TOO_LARGE`.
  - `test_fetch_name_fallbacks`: `filename*=UTF-8''Settings%20%E2%80%BA%20x.jpg` → `"Settings › x.jpg"`; no header and no tag name → last path segment.
  - `test_fetch_unsupported`: patched cache returns `None` → `UNSUPPORTED`.
  - `test_fetch_bad_url`: `Upload(url="https://evil.com/x")` → `BAD_URL`, no HTTP call.
  - `test_fetch_timeout`: patched `UPLOAD_TIMEOUT_S` tiny, server sleeps → `DOWNLOAD_FAILED`, reason `"timed out"`.
- [ ] **Step 6: Run** → FAIL.
- [ ] **Step 7: Implement `LinearClient.fetch_upload` and `uploads.fetch`.** `fetch_upload` maps the URL's path onto `self._upload_base` (production: identical host), sends `Authorization: Bearer <token>` + `User-Agent`, `allow_redirects=False`, `timeout=aiohttp.ClientTimeout(total=UPLOAD_TIMEOUT_S)`, reads with `gateway.platforms.base.read_httpx_body_with_limit(resp, media_type="Linear upload", body=resp.content.iter_chunked(65536))` (its `ValueError` → `TOO_LARGE`), renews once on 401 via `_renew_after_401`. `fetch` checks `is_upload_url`, the size pre-check against `get_inbound_media_max_bytes()` (0 = no cap), then `cache_media_bytes_async(data, filename=name, mime_type=mime)`; `Fetched.mime` = cached mime or `"application/octet-stream"`. Reasons format sizes in MB (`f"{n / 1_000_000:.0f} MB"`).
- [ ] **Step 8: Run** `.venv/bin/pytest tests/test_uploads.py tests/test_linear_client.py -q` → PASS; full suite → PASS.
- [ ] **Step 9: Commit** `feat: parse and fetch Linear uploads with the app token (RET-311)`.

### Task 2: Session-message uploads reach the turn — RET-350

**Files:**
- Modify: `hermes_linear/models.py` (`StartTurn.uploads`), `hermes_linear/router.py` (scan per spec §1.1, metadata log), `hermes_linear/turns.py` (`_hand_off`)
- Test: `tests/test_router_agent.py`, `tests/test_adapter_inbound.py` (or a new `tests/test_turn_uploads.py`)

**Interfaces:**
- Consumes: `uploads.find`, `uploads.strip_elements`, `uploads.fetch`, `Upload`, `Fetched`, `UploadError`, `MAX_TURN_UPLOADS` (Task 1).
- Produces: `StartTurn.uploads: tuple[Upload, ...] = ()` (last field, defaulted).

- [ ] **Step 1: Write failing router tests:**
  - `test_created_delegation_scans_request_not_issue`: `promptContext` with an image in `<issue><description>` and a file embed in `<user-request>` → the `StartTurn.uploads` holds only the embed's `Upload`.
  - `test_prompted_scans_body`: prompted activity body with two uploads → both, in order.
  - `test_mention_join_scans_thread_portion` and `test_chat_created_scans_body`: one upload each.
  - `test_control_answer_has_no_uploads`: a prompted reply that resolves a pending control → `ResolveControl` (unchanged), nothing fetched.
  - `test_activity_metadata_logged`: an event whose `agentActivity` has `sourceMetadata` → one INFO record containing `sourceMetadata=` and the JSON; none when both `sourceMetadata` and `contextualMetadata` are absent/null (`caplog`).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement in `router.py`:** the `turn(...)` helper takes the scanned text and sets `uploads=tuple(uploads.find(scan))`; scan text per spec §1.1 (delegation/mention session: `strip_elements(promptContext, "issue", "guidance")`; join: `_thread_portion(...)`; chat created: the chosen body minus `guidance`; prompted: `content.body`). Metadata log once per agent-session event in the common entry (before ticket/chat split), capped at `PAYLOAD_LOG_CAP`.
- [ ] **Step 4: Run** router tests → PASS.
- [ ] **Step 5: Write failing hand-off tests** (engine with a fake `handle_message` capturing the `MessageEvent`; `uploads.fetch` monkeypatched):
  - `test_hand_off_sets_media_lists`: two uploads fetched → `event.media_urls == [p1, p2]`, `media_types == ["application/pdf", "image/jpeg"]`, `media_filenames == ["a.pdf", "b.jpg"]`, `message_type` TEXT.
  - `test_hand_off_failure_line`: one `UploadError("TOO_LARGE", reason="too large (300 MB > 128 MB)")` → text starts with `[Linear file "x.pdf" not downloaded: too large (300 MB > 128 MB)]`, the other file still attached, the turn still handed off.
  - `test_hand_off_caps_ten`: 12 uploads → 10 fetch calls, text has `[2 more Linear files not downloaded: at most 10 per message]`.
  - `test_fetch_after_ack`: the fetch stub asserts the ack task is done when called.
  - `test_failure_name_falls_back_to_url_segment`: a failing `Upload` with `name=None` → the line names the last path segment.
- [ ] **Step 6: Run** → FAIL.
- [ ] **Step 7: Implement in `turns.py::_hand_off`:** after the ack wait and context assembly, `asyncio.gather` the first `MAX_TURN_UPLOADS` fetches (`return_exceptions=True`; anything not `Fetched`/`UploadError` becomes `DOWNLOAD_FAILED` with its type name, logged at WARNING); failure lines + overflow line joined above `text`; pass `media_urls`, `media_types`, `media_filenames` to `MessageEvent`. INFO log `linear: turn <mid>: <k> files attached, <f> not downloaded` when any upload exists. The client is `self` adapter's client (engine already has a client accessor; if not, inject a `fetch` callable in `TurnEngine.__init__` defaulting to `uploads.fetch` bound to the adapter's client).
- [ ] **Step 8: Run** full suite → PASS.
- [ ] **Step 9: Commit** `feat: files and images on session messages reach the turn as media (RET-311)`.

### Task 3: `linear_download` tool — RET-351

**Files:**
- Create: `hermes_linear/tools_download.py` (self-registering, imported at the bottom of `agent_tools.py`)
- Modify: `hermes_linear/agent_tools.py` (bottom import, `__all__`), `tests/test_plugin_register.py` (tool roster)
- Test: `tests/test_tools_download.py`

**Interfaces:**
- Consumes: `uploads.fetch`, `uploads.is_upload_url`, `Upload`, `UploadError` (Task 1); `agent_tools._tool`, `_Refusal`.
- Produces: tool `linear_download` (`{"url": string}` required), result `{"ok": True, "path", "name", "mime", "size"}` or `{"ok": False, "error": code, "message": reason}`.

- [ ] **Step 1: Write failing tests:** `test_schema_and_registration` (name in `TOOL_SCHEMAS`/`TOOL_HANDLERS`, not in `tool_approval.GATED_TOOLS`, `required == ["url"]`); `test_download_ok` (fetch stub returns `Fetched` → result dict exact); `test_download_signed_url_ok` (passes `Upload(url=unsigned(url))`); `test_bad_url` (`https://example.com/x` → `BAD_URL`, message names `uploads.linear.app`, fetch not called); `test_bad_args` (extra key → `BAD_ARGS`; missing url → `BAD_ARGS`); `test_failures_map` (each `UploadError` code → that `error`, `message` = reason); `test_works_outside_session` (no Linear session bound → still `ok`).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement** as an ungated `_tool(parse, body)` like `tools_project._read_tool`; description per spec §2 ("Download a Linear upload (an uploads.linear.app link from a description, comment, document or attachment) as the Linear app and return a local path; open it with read_file or vision. Other hosts are refused (BAD_URL).").
- [ ] **Step 4: Run** full suite → PASS (update the roster list in `test_plugin_register.py`).
- [ ] **Step 5: Commit** `feat: linear_download fetches Linear uploads found through API reads (RET-311)`.

### Task 4: Guidance stored per session; stripped from `promptContext` — RET-352

**Files:**
- Modify: `hermes_linear/store.py` (table + 2 methods), `hermes_linear/router.py`
- Create: `hermes_linear/guidance.py` (normalise + render; render is used in Task 5)
- Test: `tests/test_store.py`, `tests/test_router_agent.py`, `tests/test_guidance.py`

**Interfaces:**
- Produces:
  - `guidance.normalise(raw: Any) -> list[dict]`: each `{"body", "origin": "team"|"workspace", "team", "team_id", "parent_id"}`; drops empty bodies; `None` → `[]`; non-list → `[]`.
  - `Store.set_guidance(agent_session_id: str, rules: list[dict]) -> None`; `Store.guidance(agent_session_id: str) -> list[dict] | None` (None = never stored).
  - Table `session_guidance (agent_session_id TEXT PRIMARY KEY, rules TEXT NOT NULL, updated_at TEXT NOT NULL)` via `CREATE TABLE IF NOT EXISTS` in the schema script (no `SCHEMA_VERSION` bump).

- [ ] **Step 1: Write failing tests:** `test_normalise_team_and_workspace` (Team origin with `team {id,key,name,displayName,parentId}` → `origin "team"`, `team` = `displayName or name`; Organization → `origin "workspace"`); `test_normalise_drops_empty`; `test_store_guidance_roundtrip` (set, get, overwrite, survives reopen of the same DB file); router: `test_guidance_stored_on_created_and_prompted`, `test_guidance_absent_key_keeps_stored`, `test_guidance_null_clears` (`guidance: null` → stored `[]`), `test_guidance_stored_even_when_actor_refused`, `test_prompt_context_guidance_stripped` (delegation turn text contains no `<guidance>`; `<user-request>` kept), same for mention session and chat created.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.** Router: in the agent-session entry, before the actor check (both ticket and chat paths), `if "guidance" in event: store.set_guidance(sid, guidance.normalise(event["guidance"]))`. Strip with `uploads.strip_elements(text, "guidance")` wherever `promptContext` becomes turn text.
- [ ] **Step 4: Run** full suite → PASS.
- [ ] **Step 5: Commit** `feat: store agent guidance per session and drop it from promptContext (RET-311)`.

### Task 5: `pre_llm_call` hook injects guidance every turn — RET-353

**Files:**
- Modify: `hermes_linear/guidance.py` (`render`), `hermes_linear/hooks.py` (`on_pre_llm_call`), `hermes_linear/plugin.py` (register)
- Test: `tests/test_guidance.py`, `tests/test_hooks_guidance.py`, `tests/test_plugin_register.py`

**Interfaces:**
- Consumes: `Store.guidance`, `Store.turn`, `Store.latest_turn_for_chat`, `hooks._session` (existing), `guidance.normalise` (Task 4).
- Produces: `guidance.render(rules: list[dict]) -> str | None` (None for no rules); `GUIDANCE_MAX = 8_000`; `hooks.on_pre_llm_call(**kw) -> dict | None`.

- [ ] **Step 1: Verify the binding assumption.** Read Hermes's path from `gateway/run_turn*.py` to `agent/turn_context.py::_collect_pre_llm_call_context` and confirm the agent thread runs inside the context where `set_session_vars` was applied (same as `pre_tool_call`). Record the finding (file:line) in the commit message. If NOT bound, implement the spec §3.3 fallback (platform kwarg `"linear"` + store lookup by `session_id` recorded at admission) and say so in the task report.
- [ ] **Step 2: Write failing render tests:** `test_block_exact_copy` (one team rule "Be terse", one workspace rule "Use UK spelling" → exactly the spec §3.3 block); `test_team_nearest_first` (team B with `parent_id` = team A's id, A listed first in input → B's section before A's); `test_block_skips_empty_rules`; `test_render_none_for_no_rules`; `test_cap_keeps_whole_rules` (rules summing past 8,000 → output ≤ 8,000 + marker length, ends with `[guidance truncated]\n</linear-guidance>` and no partial rule).
- [ ] **Step 3: Write failing hook tests** (bind session vars with `gateway.session_context.set_session_vars` as existing hook tests do; a live adapter in `adapter_mod.ADAPTERS` with a store holding a turn row):
  - `test_hook_returns_block_for_linear_turn`: turn row for `HERMES_SESSION_MESSAGE_ID` → `{"context": render(rules)}`.
  - `test_hook_falls_back_to_latest_turn_for_chat`: no row for the message id → found by chat/thread.
  - `test_hook_none_off_linear`: platform `slack` → `None`; nothing bound → `None`.
  - `test_hook_none_without_guidance`: stored `[]` or never stored → `None`.
  - `test_hook_swallows_errors`: store raising → `None`.
  - `test_plugin_registers_pre_llm_call` in `test_plugin_register.py`.
- [ ] **Step 4: Run** → FAIL.
- [ ] **Step 5: Implement** `render` (spec §3.3 ordering and cap) and `on_pre_llm_call` (spec §3.3; no network, no loop hop); register in `plugin.register` next to the tool hooks.
- [ ] **Step 6: Run** full suite → PASS.
- [ ] **Step 7: Commit** `feat: agent guidance reaches every turn through pre_llm_call (RET-311)`.

### Task 6: Initiatives: scopes, client, directory and `linear_initiative` — RET-354

**Files:**
- Modify: `hermes_linear/linear_client.py` (`SCOPES`, queries, 4 methods), `hermes_linear/setup_cli.py` (`SCOPES`), `hermes_linear/directory.py` (kind `initiatives`), `hermes_linear/tool_approval.py` (`GATED_TOOLS`, `FIELD_TYPES`), `hermes_linear/agent_tools.py` (bottom import, `__all__`)
- Create: `hermes_linear/tools_initiative.py`
- Test: `tests/test_tools_initiative.py`, `tests/test_linear_client.py`, `tests/fake_workspace.py`, `tests/test_tool_approval.py`, `tests/test_plugin_register.py`, `tests/test_tools_document.py`

**Interfaces:**
- Produces:
  - `LinearClient.initiatives() -> list[dict]` (`{id, name, status, health, owner, target_date}`, all pages, ordered by name);
  - `LinearClient.initiative_detail(initiative_id: str, updates: int) -> dict` (spec §4.2 `get` shape);
  - `LinearClient.project_initiatives(project_id: str) -> list[dict]` (`{id, name}`);
  - `LinearClient.initiative_update_create(initiative_id: str, body: str, health: str | None) -> dict` (`{id, url}`);
  - directory kind `"initiatives"` → `c.initiatives()`, miss code `INITIATIVE_NOT_FOUND`, candidate keys `("id", "name")`;
  - tool `linear_initiative` with `action` `get|list|post_update`, args `initiative`, `updates`, `status`, `body`, `health`.
- FakeWorkspace gains `initiatives` (id → row), `initiative_updates` (id → list), `add_initiative(id, name, *, projects=(), status="Active")`, and the four client methods.

- [ ] **Step 1: Write failing client tests** (FakeLinear): `test_scopes_include_initiatives` (token request form `scope == "read,write,app:mentionable,app:assignable,initiative:read,initiative:write"`); `test_initiative_update_create_input` (variables `{initiativeId, body, health}` and `health` omitted when None); `test_initiative_detail_shape`; `test_missing_initiative_scope_maps` (`FORBIDDEN` message containing `initiative:read` → `LinearError` code `MISSING_SCOPE`).
- [ ] **Step 2: Write failing tool tests** (mirroring `tests/test_tools_project.py` fixtures):
  - `test_schema_and_registration` (in `GATED_TOOLS`; `FIELD_TYPES["linear_initiative"] == {"action": "string", "initiative": "string", "updates": "integer", "status": "string", "body": "string", "health": "string"}`).
  - `test_get_by_name_and_uuid`; `test_get_defaults_to_session_projects_single_initiative`; `test_get_default_ambiguous_or_none_not_found` (candidates listed); `test_get_outside_without_initiative_not_found`; `test_get_updates_default_3_max_20`; `test_get_cuts_bodies_4000`; `test_get_never_asks`.
  - `test_list_all_and_status_filter` (case-insensitive `active`); `test_list_caps_50` (`truncated: true`).
  - `test_post_update_always_asks` (session ticket's own initiative: first call `APPROVAL_REQUIRED`, card target `- initiative "<name>"`, no write; approved re-call writes once); `test_post_update_health_map` (`on_track`→`onTrack`, Linear spellings accepted; bad → `BAD_ARGS`); `test_post_update_requires_body`; `test_post_update_linear_call_without_ticket_refused` (`NOT_LINEAR_SESSION`); `test_post_update_outside_deny` (per `outside_session_writes`); `test_missing_scope_message` (client raises `MISSING_SCOPE` → result message mentions restarting the gateway).
  - `test_document_initiative_container_named` in `tests/test_tools_document.py` (an initiative document → `{"kind": "initiative", "id", "name"}` with the name).
- [ ] **Step 3: Run** → FAIL.
- [ ] **Step 4: Implement** client methods/queries (introspect field names against `~/.hermes/profiles/raymond/workspace/hermes-linear/ret-296-scoping/schema.graphql`: `Initiative`, `InitiativeUpdate`, `InitiativeUpdateCreateInput`, `Project.initiatives`), `SCOPES` in both files, the directory kind, and `tools_initiative.py` following `tools_project.py` (`_read_tool` for `get`/`list`, `_write_tool` gated `"linear_initiative"`; `agent_tools._scope_target(ctx, row, "initiative")` always on `post_update`, then `_check_gate`). Extend `Gate.record_target`'s docstring kinds. `MISSING_SCOPE` message: `"This install's Linear token predates the initiative scopes: restart the gateway so the plugin fetches a token with initiative:read/initiative:write."`.
- [ ] **Step 5: Run** full suite → PASS.
- [ ] **Step 6: Commit** `feat: linear_initiative reads initiatives and posts approval-gated updates; initiative scopes (RET-311)`.

### Task 7: Docs and bundled skill — RET-355

**Files:**
- Modify: `README.md`, `hermes_linear/skills/manage-superpowers/SKILL.md`, `hermes_linear/setup_cli.py` (only if Task 6 left wording), `plugin.yaml` description/version only if the repo convention bumps on features (check `git log -p plugin.yaml`; follow it)
- Test: existing packaging/README tests

- [ ] **Step 1:** README: tool table rows for `linear_download` and `linear_initiative`; "How it behaves" rows "Files on session messages" (download rules, cap, 10/message, failure line) and "Agent guidance" (every turn, team before workspace); scope list with the two initiative scopes; the limitation line becomes "Customers and project-level agent sessions are not handled. Initiatives are readable and updatable (`linear_initiative`); initiative documents are readable but not created."
- [ ] **Step 2:** SKILL.md: "The fifteen tools" → "The seventeen tools"; add `linear_download` (`url`: an `uploads.linear.app` link → local `path`) and `linear_initiative` (`action`: `get|list|post_update`, `initiative?`, …; every `post_update` asks) entries; the sentence "Every `linear_project` write asks" becomes "Every `linear_project` and `linear_initiative` write asks".
- [ ] **Step 3: Run** `.venv/bin/pytest -q` → PASS; `hermes plugins validate .` → `Validation passed.`
- [ ] **Step 4: Commit** `docs: session files, guidance and initiatives in README and skill (RET-311)`.
