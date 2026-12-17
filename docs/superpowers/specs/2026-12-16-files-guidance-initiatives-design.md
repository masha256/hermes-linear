# Session prompt files, guidance on every turn, and initiatives — design

Linear: RET-311

Status: approved in the RET-311 thread (scope, Q1–Q3 and the design sections 1–4), 2026-12-16.
Sub-project D, last in build order (B → A → C → D), of the RET-296 umbrella (Linear Workbench).

## Goal

Everything a user hands the agent in a Linear session reaches the model, and the agent can work
with initiatives:

- files and images attached to session messages are downloaded and given to the turn the way
  Slack or Telegram uploads are (a note per file, small text inlined, images to vision);
- the agent can download any Linear upload it finds through the API (`linear_download`);
- the workspace's and team's agent guidance reaches every turn, not only the first;
- the agent reads initiatives and posts initiative updates (`linear_initiative`).

Constraints: public Hermes plugin API only, no core changes. The `requires_hermes` floor
(`>=0.23.3`) already exposes everything used here (`gateway.platforms.base` media helpers,
`MessageEvent.media_filenames`, the `pre_llm_call` hook); checked against the v0.23.3 tag.

## Decisions

| # | Question | Decision |
|---|---|---|
| Q0 | Scope | Files, images and guidance a user hands the agent reach the model on every turn; initiatives readable and updatable like projects. |
| Q1 | Which uploads are downloaded | **Session messages + a download tool.** Uploads in what the user wrote in the session (the first turn's request/thread, every follow-up prompt) are downloaded automatically; `linear_download(url)` fetches uploads the agent finds via API reads. The issue description is not auto-downloaded. |
| Q2 | How guidance reaches every turn | **`pre_llm_call` hook** injecting the newest stored guidance each turn (ephemeral, survives compression, never in the transcript). |
| Q3 | Initiative writes | **Read + `post_update`; every initiative update asks** (as every `linear_project` write does, RET-122 Q3). Mike's first pick (free inside the session's initiatives) was reversed on push-back: an initiative update is broader and more visible than a project update. |

## Facts measured before the design (2026-12-16)

- **Upload markup** (scan of 301 prompt activities over 73 sessions, plus a probe reply on this
  ticket). Images: `<linear-image>{"type":"image","attrs":{"src":"https://uploads.linear.app/…","title":"<file name>","width":…,"height":…}}</linear-image>`
  (an optional `quality="preview"` attribute appears in descriptions). Files:
  `<linear-embed node-type="file">{"uploadState":"finished","uploadId":null,"href":"https://uploads.linear.app/…?signature=…","name":"Highlife Collection 2023 Owner's Manual.pdf","size":3425496,"mimetype":"application/pdf","displayWidth":null}</linear-embed>`.
  Not Markdown links.
- **Signed vs unsigned.** The webhook copy carries `?signature=<JWT>`; the JWT's `exp − iat` is
  43,200 s (12 h). The API's stored copy (activity bodies, descriptions) has no signature. The
  unsigned URL returns 401 without auth and 200 with `Authorization: Bearer <app token>`
  (`content-type` correct, `content-length` set, `content-disposition` carries the file name with
  an RFC 5987 `filename*`).
- **Metadata.** `AgentActivity.sourceMetadata` was null on 294/301 prompt activities; the other 7
  were `{"type":"comment","agentSessionMetadata":{"sourceCommentId":…}}`. `contextualMetadata`
  exists in the schema only on `AgentActivityCreateInput` (not readable through the API).
- **Guidance.** Webhook `AgentSessionEventWebhookPayload.guidance: [GuidanceRuleWebhookPayload!]`
  (`body` markdown; `origin` = `OrganizationOriginWebhookPayload {type: "Organization"}` |
  `TeamOriginWebhookPayload {type: "Team", team {id key name displayName parentId}}`). The schema
  says "the nearest team-specific guidance should take highest precedence" and that
  `promptContext` is present only for `created`; it says nothing to limit `guidance`. No turn on
  neo or Raymond has ever carried a `<guidance>` element: none is configured in this workspace.
- **Guidance today.** A delegation's first turn gets the whole `promptContext` (guidance
  included). A follow-up prompt gets only its body. A mention joining a delegated session gets
  `_thread_portion(promptContext)`: guidance dropped. First-turn guidance can be compressed away.
- **Initiatives.** Without the scope Linear refuses: `FORBIDDEN: initiative:read or
  initiative:write required for app user to read initiative data`. A client-credentials token
  requested with `initiative:read,initiative:write` added is granted as is (no app-settings
  change, no reinstall; probed on Neo). The workspace currently has no initiatives.
  `initiativeUpdateCreate(input: {initiativeId!, body, health})` exists
  (`InitiativeUpdateHealthType`: `onTrack|atRisk|offTrack`).
- **Hermes media path.** `gateway.platforms.base` (public): `get_inbound_media_max_bytes()`
  (`gateway.max_inbound_media_bytes`, default 128 MiB, 0 = no cap),
  `read_httpx_body_with_limit(response, media_type=…, body=…)` (aiohttp via
  `body=resp.content.iter_chunked(n)`), `cache_media_bytes_async(data, filename=, mime_type=,
  default_kind=) -> CachedMedia(path, mime, kind, display_name)`. Core's
  `_prepend_inbound_document_notes` adds a note per non-image/audio/video file in
  `event.media_urls` (with `media_types` and `media_filenames`) and inlines small text files;
  images go to vision.

## 1. Files on session messages

### 1.1 Which text is scanned

`uploads.find(text) -> list[Upload]` where `Upload = {url, name, size, mime}`; `url` is the
unsigned form (query string dropped), de-duplicated by `url`, first occurrence order. Recognised:

1. `<linear-image …>{json}</linear-image>`: `attrs.src`, name `attrs.title` (else the last path
   segment), no size, mime unknown.
2. `<linear-embed node-type="file">{json}</linear-embed>`: `href`, `name`, `size`, `mimetype`.
   An `uploadState` other than `finished` is skipped.
3. A Markdown link or image `[..](https://uploads.linear.app/…)`, `![..](…)`: the link text as
   name.

Malformed JSON inside a tag: the tag is skipped (DEBUG log). Only `https://uploads.linear.app/`
URLs count (`uploads.is_upload_url`: scheme https, host exactly `uploads.linear.app`, no
userinfo, no port).

Text scanned per turn (router, before the header is added):

- `created`, delegation: `promptContext` minus the `<issue>` element and minus `<guidance>`
  (what remains is the `<user-request>`/thread parts).
- `created`, mention joining a delegated session: `_thread_portion(promptContext)` (as today).
- `created`, mention session: as for a delegation.
- `created`, chat: the chat's body as built today (`promptContext`, else activity body, else the
  comment body), minus `<guidance>`.
- `prompted`: the activity's `content.body`.

A control answer (`ResolveControl`) never downloads.

`StartTurn` gains `uploads: tuple[Upload, ...]` (default empty). The router only parses; no I/O.

### 1.2 Fetching (`uploads.fetch`)

`async fetch(client, upload) -> Fetched | Failed`:

- Refuse any URL `is_upload_url` rejects (`BAD_URL`).
- Size pre-check: a known `size` over `get_inbound_media_max_bytes()` (when non-zero) fails
  `too large (<size> > <cap>)` with no request.
- `GET <unsigned url>` with `Authorization: Bearer <app token>` (from `LinearClient`'s token,
  renewed once on 401 exactly as `gql` does), `User-Agent` as the client's,
  `allow_redirects=False`, total timeout `UPLOAD_TIMEOUT_S = 60`. Any non-200 (a 3xx included)
  fails with `HTTP <status>`.
- Body read through `read_httpx_body_with_limit(resp, media_type="Linear upload",
  body=resp.content.iter_chunked(64 KiB))`; its `ValueError` fails `too large`.
- Name: the tag's name, else `content-disposition` (`filename*` preferred), else the last path
  segment. Mime: the response `content-type` (parameters dropped), else the tag's.
- `cache_media_bytes_async(data, filename=name, mime_type=mime)`; `None` fails `unsupported`.
  The result `CachedMedia(path, mime, kind, display_name)` is the `Fetched`.

The token is never put on any request but these; it never appears in logs or results.

### 1.3 Giving them to the turn

In `TurnEngine._hand_off`, before building the `MessageEvent`: fetch `d.uploads[:MAX_TURN_UPLOADS]`
(`MAX_TURN_UPLOADS = 10`) concurrently, at most `UPLOAD_CONCURRENCY = 3` at a time (final
review: each download is buffered up to the cap). Each `Fetched` appends to `media_urls` (path),
`media_types` (mime) and `media_filenames` (display name). Each `Failed` adds one line to the
turn text, above the body: `[Linear file "<name>" not downloaded: <reason>]`. Uploads past the
tenth add `[<n> more Linear files not downloaded: at most 10 per message]`. The
`MessageEvent`'s `message_type` stays TEXT: core routes each item by its own MIME first
(`_event_media_kind_is`, `_classify_inbound_media`: "per-attachment MIME wins over the
message-level type"), so images go to vision, audio to transcription, video to the video path,
and everything else gets a document note. `media_types` is therefore always set (the cached
MIME, `application/octet-stream` when unknown).

Fetching happens after the ack is posted (the ack already waits ≤ `ACK_TIMEOUT_S`), so a slow
download never delays Linear's 10-second acknowledgement. Downloads are skipped for a turn that
was interrupted before hand-off.

### 1.4 Logging

Every agent-session webhook logs at INFO, capped at `PAYLOAD_LOG_CAP`:
`linear: session <sid> <action> activity metadata: sourceMetadata=<json> contextualMetadata=<json>`,
only when either is present (non-null). Upload counts per turn and each failure: INFO, with the
name, never the URL's signature.

## 2. `linear_download`

New read tool, not gated, available in and outside Linear sessions (registered like the other
read tools; it does not appear in `GATED_TOOLS`).

- Args: `url` (required). Anything else is `BAD_ARGS`.
- `url` must pass `is_upload_url` (signed or unsigned; the query is dropped): else `BAD_URL`
  with a message naming the allowed host.
- Fetch as §1.2. Results: `{"ok": true, "path", "name", "mime", "size"}`; failures
  `{"ok": false, "error": "TOO_LARGE"|"DOWNLOAD_FAILED"|"UNSUPPORTED", "message"}`.
- Description tells the agent: use it for `uploads.linear.app` links found in descriptions,
  comments and documents; open the path with `read_file` or vision.

## 3. Guidance on every turn

### 3.1 Store

New table `session_guidance (agent_session_id TEXT PRIMARY KEY, rules TEXT NOT NULL,
updated_at TEXT NOT NULL)`; `rules` is the JSON list as normalised below. `Store.set_guidance(sid,
rules)`, `Store.guidance(sid) -> list | None`. Created with `CREATE TABLE IF NOT EXISTS` (no
schema version bump needed; existing DBs gain it on open).

### 3.2 Router

For every agent-session event (`created`/`prompted`, ticket or chat) whose payload has the key
`guidance` (a list; `null` treated as `[]`), the router stores the normalised list for that
session before deciding anything (a refused actor's event still updates it: guidance is
workspace configuration, not user input). Normalised rule: `{"body": str, "origin": "team" |
"workspace", "team": "<name>" | None, "team_id": str | None, "parent_id": str | None}`; rules
with an empty body are dropped. A payload without the key leaves the stored value as is.

The `<guidance>…</guidance>` element is removed from `promptContext` everywhere the router uses
it (delegation, mention, chat), so the hook's block is the only copy.

### 3.3 `pre_llm_call` hook (`hooks.on_pre_llm_call`)

Registered with `ctx.register_hook("pre_llm_call", …)`. Uses the tool hooks' `_session(kw)`
(bound `HERMES_SESSION_PLATFORM` is Linear, else `None`); for each live adapter's store, the
turn row `store.turn(HERMES_SESSION_MESSAGE_ID)`, else
`store.latest_turn_for_chat(HERMES_SESSION_CHAT_ID, HERMES_SESSION_THREAD_ID)`, gives the
`agent_session_id`; reads `Store.guidance(sid)`; returns `{"context": block}` or `None`. Store
reads only (thread-safe; the hook runs on the agent's thread, so it never reads the engine's
in-flight dict), no network, no loop hop. Any exception: `None` and a DEBUG log. Not a Linear
session, or no turn row (Slack, CLI, cron): `None`.

Block:

```
<linear-guidance>
Guidance configured in Linear for this agent. Team guidance outranks workspace guidance.

## Team: <name>
<body>

## Workspace
<body>
</linear-guidance>
```

Ordering: team rules first, nearest team first (a team whose `parent_id` is another listed
team's `team_id` comes before that parent; otherwise Linear's order), then workspace rules.
Capped at `GUIDANCE_MAX = 8_000` chars (the cut keeps whole rules from the top, cuts the
first rule that does not fit to the remaining room, drops the rest and ends with
`[guidance truncated]`; amended in the final review so one long rule can't silence all
guidance).

Verify in T-guidance (first step, reading core's dispatch path): `pre_llm_call` fires on the
agent's thread with the gateway session ContextVars bound, as the tool hooks do. If not, fall
back to the hook's own `platform` kwarg (`"linear"`) plus a store lookup by the hook's
`session_id`, recorded per turn at admission.

## 4. Initiatives

### 4.1 Scopes

`linear_client.SCOPES` and `setup_cli.SCOPES` add `initiative:read,initiative:write`. Existing
installs get them on the next token fetch (startup or 401 renewal). README's scope list and the
"not handled" line change; setup prints the new list.

### 4.2 `linear_initiative`

Actions:

- `get` (`initiative?`, `updates?` 0–20, default 3): `{id, name, url, status, health,
  owner {name}, target_date, description (content, cut at 4,000), parent {id,name},
  sub_initiatives [{id,name,status}], projects [{id,name,status}], documents [{id,title,url}],
  updates [{id, body (cut at 4,000), health, author, created_at, url}]}`; result capped as
  `tools_read.trim` (oldest updates dropped first).
- `list` (`status?`: `planned|active|completed`, case-insensitive): up to 50 `{id, name, status,
  health, owner, target_date}` ordered by name; `truncated: true` past 50.
- `post_update` (`initiative?`, `body` required non-empty, `health?`
  `on_track|at_risk|off_track` and Linear's own spellings): **always asks**
  (`agent_tools._scope_target(ctx, initiative, "initiative")` → target line
  `- initiative "<name>"`), then `initiativeUpdateCreate`. Not idempotent. Inside a Linear
  session it needs the session ticket (`NOT_LINEAR_SESSION` otherwise, as `linear_project`);
  outside, `outside_session_writes` applies.

`initiative` resolves by UUID, else exact name (case-insensitive), through a new directory kind
`initiatives` (workspace-wide, cached like `projects`); a miss is `INITIATIVE_NOT_FOUND` with
`candidates` (names). Without `initiative`: the session ticket's project's initiatives
(`project.initiatives`); exactly one is used, none or several is `INITIATIVE_NOT_FOUND` with
those (or all) as candidates. Outside a session with no `initiative`: `INITIATIVE_NOT_FOUND`.

`get`/`list` are reads (ungated, never record a target). `linear_initiative` joins
`GATED_TOOLS`; its approval card text follows `linear_project`'s.

A `FORBIDDEN` naming the initiative scope (an install whose token predates the change and was not
renewed) is `MISSING_SCOPE` with a message: "restart the gateway so the plugin fetches a token
with initiative:read/initiative:write".

### 4.3 Documents

`linear_client._initiative` keeps its FORBIDDEN fallback but now normally names the initiative;
`linear_document get` shows `{"kind":"initiative","id","name"}`. Creating initiative documents
stays out of scope.

## 5. Docs and skill

- README: tool table rows for `linear_download` and `linear_initiative`; "How it behaves" rows
  for session files and guidance; scope list; limitation line no longer lists initiatives (still
  lists customers and project-level agent sessions); initiative documents readable.
- Bundled skill `manage-superpowers`: "fifteen tools" → seventeen, two new entries.
- `docs/development.md`: nothing (no workflow change).

## 6. Testing

Unit (fake Linear and aiohttp test server where the repo already uses them):

- `uploads.find`: each markup form, signed → unsigned, de-dup, non-uploads hosts, malformed JSON,
  non-finished embeds, `<issue>`/`<guidance>` stripped before scanning on `created`.
- `uploads.fetch`: bearer only to the upload host; no redirect follow; 401 renew; size
  pre-check; cap during read; name from `content-disposition` `filename*`; unsupported.
- Hand-off: `MessageEvent` media lists in order; failure lines; the 10-file limit; fetch after
  ack.
- `linear_download`: BAD_URL, BAD_ARGS, success, failures; works with no session.
- Guidance: router stores on created/prompted, keeps on absent key, clears on `[]`, strips
  `<guidance>`; block ordering, cap; hook returns None off-Linear, block for an in-flight turn.
- `linear_initiative`: get/list shapes, resolution and defaults, post_update always gated
  (first pass `APPROVAL_REQUIRED`, approved pass writes), `MISSING_SCOPE`.
- Scopes string; README/skill tool counts (packaging test if one exists).

### 6.1 Live test (after the final review, before the PR)

On Neo (deploy the branch with `scripts/deploy-live`), in `hermes linear test project`:

1. Delegate a ticket whose first prompt carries a PDF and an image; the agent describes both.
2. A follow-up prompt with a `.txt` file; its text is inlined.
3. `linear_download` on an unsigned upload URL read through `linear_issue_get`.
4. Set workspace guidance and a team guidance (Settings → Agents), then delegate and prompt:
   the block appears on both `created` and `prompted` turns; log whether `prompted` webhooks
   carry `guidance` (record the answer in this spec).
5. Create a test initiative with the test project; `linear_initiative get/list`; `post_update`
   asks, then posts.
6. Check the INFO metadata log lines for real `sourceMetadata`/`contextualMetadata` shapes and
   record them here.

Remove the test guidance and archive the test initiative afterwards.

### 6.2 Live test result (2026-12-17, Neo on a4874d3, ticket RET-356)

| # | Check | Result |
|---|---|---|
| 1 | Files on session messages | **Pass for images.** A follow-up prompt with `<linear-image>` (no `title`) logged `1 files attached, 0 not downloaded`, and the agent described the image through vision. A PDF wasn't sent as a session message (Mike's first try was a plain comment). The `<linear-embed node-type="file">` path ran against the real markup captured from Mike's reply on RET-311: `uploads.find` → `uploads.fetch` with the live app token returned `application/pdf`, 3,425,496 bytes, named from the tag. The hand-off is shared with the image path. |
| 2 | `.txt` inlined | Not run (skipped). Core inlines text documents; the plugin only sets `media_types`. |
| 3 | `linear_download` | **Pass.** An unsigned upload URL returned a path in Hermes's document cache, `application/pdf`, 3,425,496 bytes. On RET-356 the agent also used it on its own for the Markdown upload links in a plain comment. |
| 4 | Guidance on every turn | **Pass.** The `created` webhook carried `guidance`, stored as one workspace rule and one team rule (team name `Retrograde Capital`). Both the `created` reply and the `prompted` reply start with MANGO (team) and end with KIWI (workspace). **`prompted` webhooks carry no `guidance` key:** `session_guidance.updated_at` stayed at the `created` time, and a control answer on RET-311 stored nothing. The per-session store plus the hook is what carries guidance past the first turn. |
| 5 | Initiatives | **Pass.** `list` found the test initiative and `get` showed its project. `post_update` returned `APPROVAL_REQUIRED`, asked, and after approval posted update `a7a6af05`. The token issued after the restart has `initiative:read initiative:write`, with no app-settings change. |
| 6 | Metadata shapes | No line logged: `sourceMetadata` was null and `contextualMetadata` absent on every activity in these sessions (prompts typed in the session panel). Shapes are still unknown beyond the earlier API scan (`{type: "comment", agentSessionMetadata: {sourceCommentId}}`). |

## 7. Out of scope

Linear agent skills, agent personalization, MCP connectors, live preview/terminal/diff screens
(no API for third-party agents). Creating initiatives, initiative documents, linking projects to
initiatives. Auto-downloading uploads in issue descriptions or comments (use `linear_download`).
