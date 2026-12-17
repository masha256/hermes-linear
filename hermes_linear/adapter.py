"""Linear platform adapter: lifecycle, access policy, event worker (spec §6, §7, §8.1, §8.3).

Contracts: ``docs/hermes-integration-notes.md`` (Q1–Q10). Every source is ``chat_type="dm"``
(Q4). Turns: ``turns.TurnEngine`` (``self.turns``; FIFO Q5, stop Q6). Sessions the plugin opens
and control answers: ``sessions_open.SessionOpener`` (``self.opener``). This module keeps the
lifecycle, the access-policy host contract, decision dispatch and the base hook overrides.

Webhook events for one profile are processed strictly in order by one worker
task (route -> execute every decision -> next event). Linear calls on the
worker are bounded by ``ACK_TIMEOUT_S`` or spawned, so the next event's ack is
never held past Linear's 10 s window.

Outbound (send contract, typing, approvals, clarify, tool events): ``outbound.Outbound``
(``self.outbound``); the overrides below only delegate. ``self.event_loop`` is the loop the
tool hooks (``hooks.py``) schedule onto.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, Callable, Optional

from gateway.config import Platform, PlatformConfig
from gateway.platforms._shared import get_scoped_secret
from gateway.platforms.access_policy_mixin import OwnAccessPolicyMixin
from gateway.platforms.base import BasePlatformAdapter, ExecApprovalPrompt, SendResult
from gateway.platforms.event import MessageEvent, ProcessingOutcome

from . import questions, renderer
from .access import AccessPolicy, gateway_allow_from
from .constants import ACK_TIMEOUT_S, LISTENER_ERROR_KEY
from .linear_client import LinearClient
from .listener import ListenerProtocolError, ProfileEndpoint, error_text, get_listener
from .outbound import Outbound, media_text
from .presentation import PlanRebuilder, add_pr_link
from .models import (AddContext, AwaitDelegation, DocReply, Fatal, Ignore, Interrupt, LinkPR,
                     Refuse, Reply, ResolveControl, SetMode, SetTitle, StartTurn)
from .router import CHAT_PREFIX, RouterContext, chat_issue, route
from .sessions_open import SessionOpener, write_session_title
from .settings import (
    GLOBAL_ALLOWLIST_WARNING, Settings, SettingsError, load_scoped_settings, only_global_allowlist,
)
from .store import Store
from .sync import MANAGED_TITLE_RE
from .turns import QUEUED_ACK, TurnEngine, human_creator, snapshot_block

log = logging.getLogger(__name__)

#: Bound on the task sub-ticket lookup; it runs before the delegation's 10 s ack (RET-107).
TASK_LOOKUP_TIMEOUT_S = 3.0

PLATFORM = "linear"

#: profile name -> connected adapter (registered on connect, removed on disconnect).
ADAPTERS: dict[str, "LinearAdapter"] = {}
# Profiles whose store this process has swept (T9). Hermes waiters live in the process: only
# the first connect of a process may turn live controls pending; a reconnect (a fresh adapter,
# same process) would orphan the waiters still running.
_SWEPT_PROFILES: set[str] = set()

_CONFIG_GETTER: Callable[[str, Any], Any] | None = None


def set_config_getter(fn: Callable[[str, Any], Any] | None) -> None:
    """Plugin hook: the ``ctx.get_config`` used when no getter is passed to the adapter."""
    global _CONFIG_GETTER
    _CONFIG_GETTER = fn


class LinearAdapter(OwnAccessPolicyMixin, BasePlatformAdapter):
    ALLOW_ALL_ENV_PREFIX = "LINEAR"
    SUPPORTS_MESSAGE_EDITING = False  # Q1: no streamed previews; outbound is send()-only

    def __init__(self, config: PlatformConfig, *, settings: Settings | None = None,
                 client: LinearClient | None = None, store: Store | None = None,
                 listener: Any = None, get_config: Callable[[str, Any], Any] | None = None) -> None:
        super().__init__(config, Platform(PLATFORM))
        # Gateway operational notices (home-channel prompt, first-contact setup notes) are for
        # chat platforms; in a Linear ticket they'd land mid-turn as agent activity. Route them
        # through send_private_notice (run_notifications._deliver_platform_notice honours the
        # adapter's own ``notice_delivery``), which drops them.
        extra = getattr(self.config, "extra", None)
        if not isinstance(extra, dict):
            extra = {}
            self.config.extra = extra
        extra["notice_delivery"] = "private"
        self._settings_override = settings
        self._settings: Settings | None = settings
        self._client = client
        self._store = store
        self._listener = listener
        self._listener_injected = listener is not None  # tests; else the shared registry
        self._get_config = get_config
        # OwnAccessPolicyMixin host contract (Q4).
        self._dm_policy = self._group_policy = "allowlist"
        self._allow_from: set[str] = set()
        self._group_allow_from: set[str] = set()
        self._policy: AccessPolicy | None = None
        self._router_ctx: RouterContext | None = None
        self._profile = "default"
        self._registered = False
        self._endpoint: ProfileEndpoint | None = None
        self._events: asyncio.Queue | None = None
        self._worker: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._writer: renderer.ActivityWriter | None = None  # responses (degraded, §8.6)
        self._activity_writer: renderer.ActivityWriter | None = None  # thoughts, actions, …
        self.event_loop: asyncio.AbstractEventLoop | None = None  # for hooks.py, agent_tools.py
        self._ack_writer: renderer.ActivityWriter | None = None  # acks, refusals, control replies
        self.delegation_wait_s: float | None = None  # override of AwaitDelegation.deadline_s
        self.turns = TurnEngine(  # callables late-bound: tests replace handle_message etc.
            handle_message=lambda ev: self.handle_message(ev),
            build_source=lambda **kw: self.build_source(**kw), spawn=self._spawn,
            store=lambda: self._store, post_ack=self._post_ack, post_response=self._post_response,
            snapshot=lambda i: self.opener.snapshot(i),
            linear=lambda: self._client,
            auto_start=lambda d, snap: self.opener.maybe_auto_start(d, snap),
            session_key_of=self._base_session_key, base_owns=self._base_owns,
            base_busy=lambda sk: sk in getattr(self, "_active_sessions", {}),
            on_stop_unsettled=lambda t: self.outbound.stop_unsettled(t),
            on_safety_expired=lambda t: self.outbound.safety_expired(t))
        self.opener = SessionOpener(
            store=lambda: self._store, client=lambda: self._client,
            settings=lambda: self._settings, post_ack=self._post_ack,
            enqueue=self._enqueue_turn, submit=self._submit,
            wait_override=lambda: self.delegation_wait_s, spawn=self._spawn)
        self.outbound = Outbound(self)
        self.plans = PlanRebuilder(self)  # RET-308 superpowers plan, on outbound.writes

    last_outcome = property(lambda self: self.turns.last_outcome)

    @property
    def client(self) -> LinearClient | None:
        """The Linear client (agent tools; use only on ``event_loop``)."""
        return self._client

    stop_message_ids = property(lambda self: self.turns.stop_message_ids)

    # ------------------------------------------------------------ status

    @property
    def degraded(self) -> bool:
        """True after a failed ``response`` write (spec §8.6); acks never count."""
        return bool(self._writer and self._writer.degraded)

    @property
    def ack_degraded(self) -> bool:
        return bool(self._ack_writer and self._ack_writer.degraded)

    # ------------------------------------------------------------ access (Q4)

    def _entry_matches(self, entries, target: str) -> bool:
        return "*" in entries or target in entries

    def resolved_allowlist_user_ids(self) -> set[str]:
        """Settings UUIDs, email-resolved UUIDs, and ``*`` under allow-all."""
        return set(self._allow_from)

    async def _email_of(self, user_id: str) -> str | None:
        assert self._store is not None and self._client is not None
        row = self._store.cached_user(user_id, time.time())
        if row is not None:
            return row.email
        # Bounded: router lookups run on the event worker. A timeout raises -> denied.
        email, name = await asyncio.wait_for(self._client.user(user_id), ACK_TIMEOUT_S)
        self._store.put_user(user_id, email or None, name or None, time.time())
        return email or None

    async def _allowed(self, user_id: str | None) -> bool:
        if self._policy is None or not user_id:
            return False
        ok = await self._policy.allowed(user_id, self._email_of)
        if ok and not self._policy.open:
            self._allow_from.add(user_id)  # email-resolved UUIDs join the gateway allowlist
        return ok

    async def _task_parent(self, issue_id: str, title: str | None) -> str | None:
        """The parent's identifier if ``issue_id`` is an app-managed task sub-ticket (RET-107).

        Same test as ``linear_sync_plan``: a ``T<n> · <name>`` title, created by the app,
        whose parent is a ticket delegated to the app. A payload title that does not match
        decides without a fetch; a failed lookup allows the delegation (fail open).
        """
        if title is not None and not MANAGED_TITLE_RE.match(title):
            return None
        store, client, rctx = self._store, self._client, self._router_ctx
        if store is None or client is None or rctx is None:
            return None
        try:
            issue = await asyncio.wait_for(client.issue_get(issue_id), TASK_LOOKUP_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - includes TimeoutError and NOT_FOUND
            log.warning("linear: task sub-ticket check for %s failed: %s", issue_id,
                        type(exc).__name__)
            return None
        parent = issue.get("parent") or {}
        pt = store.ticket(parent["id"]) if parent.get("id") else None
        if (not MANAGED_TITLE_RE.match(issue.get("title") or "") or pt is None
                or pt.mode != "delegated"
                or (issue.get("creator") or {}).get("id") != rctx.app_user_id):
            return None
        return parent.get("identifier") or pt.identifier or parent["id"]

    async def _document_of(self, comment_id: str) -> dict | None:
        """The document of a document comment (RET-343), or None: best effort, bounded."""
        client = self._client
        if client is None:
            return None
        try:
            return await asyncio.wait_for(client.comment_document(comment_id),
                                          TASK_LOOKUP_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - includes TimeoutError; never echo text
            log.warning("linear: document lookup for comment %s failed: %s", comment_id,
                        type(exc).__name__)
            return None

    async def _post_doc_reply(self, d: DocReply) -> None:
        """The mention ack in a document thread (RET-310 §1.5): bounded, best effort."""
        client = self._client
        if client is None:
            return
        try:
            await asyncio.wait_for(
                client.comment_create_on_document(d.content_id, d.text, d.parent_id),
                ACK_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - the error code only, never the text
            log.warning("linear: document reply in thread %s failed: code=%s", d.parent_id,
                        getattr(exc, "code", None) or type(exc).__name__)

    # ------------------------------------------------------------ lifecycle

    def _load_settings(self) -> Settings:
        get_config = self._get_config or _CONFIG_GETTER
        if get_config is None:
            raise SettingsError("plugin config is unavailable (no get_config)")
        return load_scoped_settings(get_config, get_scoped_secret)

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if self._registered and self._worker is not None and not self._worker.done():
            log.info("linear: connect() while already connected; nothing to do")
            return True
        if self._worker is not None:
            await self._stop_worker()  # left over from a fatal unregister
        # Q3: all settings and secrets are snapshotted here, inside the profile's scope.
        try:
            settings = self._settings_override or self._load_settings()
        except SettingsError as exc:
            log.error("linear: cannot connect: %s", exc)
            self._set_fatal_error("linear_config", str(exc), retryable=False)
            return False
        self._settings = settings
        self._profile = (getattr(self, "_owner_profile", None) or "default").strip() or "default"
        if only_global_allowlist(get_scoped_secret):
            log.warning(GLOBAL_ALLOWLIST_WARNING)
        if self._client is None:
            secret = settings.client_secret
            self._client = LinearClient(settings.client_id, lambda: secret)
        try:
            await self._client.token()
            viewer = await self._client.viewer()
        except Exception as exc:  # noqa: BLE001 - never echo exception text (may hold secrets)
            code = getattr(exc, "code", None)
            log.error("linear: token/viewer check failed: %s code=%s", type(exc).__name__, code)
            self._set_fatal_error("linear_auth", "Linear token or viewer request failed",
                                  retryable=code == "NETWORK")
            return False
        if self._store is None:
            self._store = Store.open(None)
        store = self._store
        self._sweep_live_controls()
        self._policy = AccessPolicy(settings.allowed_users, settings.allow_all_users)
        self._allow_from = gateway_allow_from(settings.allowed_users, self._policy.open)
        self._router_ctx = RouterContext(store, str(viewer["id"]), self._allowed,
                                         viewer.get("displayName"), self._task_parent,
                                         document_of=self._document_of)
        self._writer = renderer.ActivityWriter(self._client)
        self._activity_writer = renderer.ActivityWriter(self._client)
        self.event_loop = asyncio.get_running_loop()
        self._ack_writer = renderer.ActivityWriter(self._client, timeout_s=ACK_TIMEOUT_S)
        self._events = asyncio.Queue()
        self._worker = asyncio.create_task(self._run_worker())

        webhook_secret = settings.webhook_secret.encode()
        self._endpoint = ProfileEndpoint(
            profile=self._profile,
            webhook_secret=lambda: webhook_secret,
            client_id=settings.client_id,
            deliver=self.deliver,
            seen=lambda wid: store.seen_webhook(wid, time.time()),
        )
        if self._listener_injected:
            listener = self._listener
            listener.register(self._endpoint)
        else:
            try:  # one listener per host:port for every profile's plugin copy (RET-181)
                listener = self._listener = get_listener(
                    settings.listener_host, settings.listener_port, self._endpoint)
            except ListenerProtocolError as exc:
                log.error("linear: %s", exc)
                self._record_listener_error(str(exc))
                await self._stop_worker()
                self._set_fatal_error("linear_listener", "Linear webhook listener protocol "
                                      "mismatch with another profile's plugin", retryable=False)
                return False
        self._registered = True
        await listener.wait_idle()
        if listener.start_error is not None:
            text = (f"Linear webhook listener {settings.listener_host}:{settings.listener_port} "
                    f"failed to start: {error_text(listener.start_error)}")
            log.error("linear: %s", text)
            self._record_listener_error(text)
            self._unregister()
            await self._stop_worker()
            self._set_fatal_error("linear_listener", text, retryable=False)
            return False
        self._record_listener_error(None)
        ADAPTERS[self._profile] = self
        self._mark_connected()
        return True

    def _sweep_live_controls(self) -> None:
        """Restart sweep (spec §8): the Hermes waiters of an earlier process are gone, so every
        ``live`` control becomes a ``pending`` question (answered as the next turn) and its
        target gets ``Blocked``; nothing is posted. Grants and approval requests are
        cleared. Once per process."""
        if self._profile in _SWEPT_PROFILES:
            return
        _SWEPT_PROFILES.add(self._profile)
        store, client = self._store, self._client
        try:
            store.drop_all_grants()
            store.drop_all_requests()
            for row in store.live_controls():
                if not row.question:  # pre-RET-94 row: cannot be framed as an answer
                    log.info("linear: dropping live control %s without question at restart",
                             row.request_id)
                    store.drop_control(row.request_id)
                    continue
                ticket = questions.blocked_target(store, row)
                if store.mark_control_pending(row.request_id, ticket) and ticket:
                    self._spawn(questions.set_blocked(client, ticket, True))
        except Exception as exc:  # noqa: BLE001 - the sweep never fails connect
            log.warning("linear: restart sweep failed: %s", type(exc).__name__)

    def _record_listener_error(self, text: str | None) -> None:
        """Keep the listener failure where `linear status` / `linear test` (another process)
        can show it; ``None`` clears it. Never fails connect."""
        try:
            if self._store is None:
                return
            if text is None:
                self._store.clear_plugin_status(LISTENER_ERROR_KEY)
            else:
                self._store.set_plugin_status(LISTENER_ERROR_KEY, text, time.time())
        except Exception as exc:  # noqa: BLE001
            log.warning("linear: could not record listener status: %s", type(exc).__name__)

    def _unregister(self) -> None:
        if self._registered and self._listener is not None:
            # Only our own endpoint: a reconnect's new adapter may already own the route.
            self._listener.unregister(self._profile, self._endpoint)
        self._registered = False
        self._endpoint = None

    async def _stop_worker(self) -> None:
        tasks = [t for t in (self._worker, *self._tasks) if t is not None and not t.done()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._worker = None
        self._tasks.clear()

    async def disconnect(self) -> None:
        self._unregister()
        self.opener.cancel_all()
        self.turns.close()  # before cancelling dispatches: a cancelled one must not release
        await self._stop_worker()  # also cancels spawned tasks (acks, dispatches, stops)
        self._events = None  # deliver() is now a logged no-op
        if ADAPTERS.get(self._profile) is self:
            del ADAPTERS[self._profile]
        if self._client is not None:
            await self._client.close()
        if self._store is not None:
            self._store.close()
            self._store = None
        self.turns.reset()
        self.outbound.reset()
        self.event_loop = None
        self._mark_disconnected()

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        issue_id = chat_issue(chat_id)
        if issue_id is None:  # RET-309: a chat (agent session with no issue)
            sid = str(chat_id or "")[len(CHAT_PREFIX):]
            return {"name": f"Linear chat {sid[:8]}", "type": "dm", "chat_id": chat_id}
        ticket = self._store.ticket(issue_id) if self._store is not None else None
        ident = (ticket.identifier if ticket else None) or issue_id
        return {"name": f"Linear {ident}", "type": "dm", "chat_id": chat_id}

    # ------------------------------------------------------------ outbound (outbound.py)

    async def send(self, chat_id: str, content: str, reply_to: Optional[str] = None,
                   metadata: Optional[dict[str, Any]] = None) -> SendResult:
        return await self.outbound.send(chat_id, content, reply_to, metadata)

    async def send_private_notice(self, chat_id: str, user_id: Optional[str], content: str,
                                  reply_to: Optional[str] = None,
                                  metadata: Optional[dict[str, Any]] = None) -> SendResult:
        """Drop gateway operational notices; Linear has no private channel and no home chat."""
        log.debug("linear: dropped gateway notice for %s (%d chars)", chat_id, len(content or ""))
        return SendResult(success=True)

    # Media (Ruling 35): rendered as markdown and sent through ``send`` with the caller's
    # metadata, so a final reply's attachments (notify, no reply_to) classify as content.
    # send_animation / send_multiple_images reach these through the base defaults.

    async def _send_media(self, kind: str, chat_id: str, ref: str, caption: Optional[str],
                          reply_to: Optional[str], metadata: Optional[dict[str, Any]],
                          file_name: Optional[str] = None) -> SendResult:
        text = media_text(kind, ref, caption, file_name)
        return await self.send(chat_id, text, reply_to=reply_to, metadata=metadata)

    async def send_image(self, chat_id: str, image_url: str, caption: Optional[str] = None,
                         reply_to: Optional[str] = None,
                         metadata: Optional[dict[str, Any]] = None) -> SendResult:
        return await self._send_media("image", chat_id, image_url, caption, reply_to, metadata)

    async def send_image_file(self, chat_id: str, image_path: str, caption: Optional[str] = None,
                              reply_to: Optional[str] = None,
                              metadata: Optional[dict[str, Any]] = None, **kwargs) -> SendResult:
        return await self._send_media("image", chat_id, image_path, caption, reply_to, metadata)

    async def send_document(self, chat_id: str, file_path: str, caption: Optional[str] = None,
                            file_name: Optional[str] = None, reply_to: Optional[str] = None,
                            metadata: Optional[dict[str, Any]] = None, **kwargs) -> SendResult:
        return await self._send_media("file", chat_id, file_path, caption, reply_to, metadata,
                                      file_name)

    async def send_video(self, chat_id: str, video_path: str, caption: Optional[str] = None,
                         reply_to: Optional[str] = None,
                         metadata: Optional[dict[str, Any]] = None, **kwargs) -> SendResult:
        return await self._send_media("file", chat_id, video_path, caption, reply_to, metadata)

    async def send_voice(self, chat_id: str, audio_path: str, caption: Optional[str] = None,
                         reply_to: Optional[str] = None,
                         metadata: Optional[dict[str, Any]] = None, **kwargs) -> SendResult:
        return await self._send_media("file", chat_id, audio_path, caption, reply_to, metadata)

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        self.outbound.typing(chat_id, metadata)  # spawns the write; never waits on Linear

    def format_tool_event(self, event: Any, *, mode: str = "all",
                          preview_max_len: int = 40) -> Optional[str]:
        return None  # tool progress comes from hooks.py, never chat-formatted text (§8.2)

    @classmethod
    def supports_exec_approval_buttons(cls) -> bool:
        return True

    async def _send_exec_approval_prompt(self, prompt: ExecApprovalPrompt) -> SendResult:
        return await self.outbound.approval_prompt(prompt)

    async def send_clarify(self, chat_id: str, question: str, choices: Optional[list],
                           clarify_id: str, session_key: str,
                           metadata: Optional[dict[str, Any]] = None) -> SendResult:
        return await self.outbound.clarify(chat_id, question, choices, clarify_id, session_key,
                                           metadata)

    async def retire_clarify_card(self, clarify_id: str, notice: str) -> None:
        await self.outbound.retire_clarify(clarify_id)  # own fixed text, never ``notice``

    async def edit_message(self, chat_id: str, message_id: str, content: str, *,
                           finalize: bool = False) -> SendResult:
        return await self.outbound.edit_message(message_id)  # approval timeout only (Q10)

    # ------------------------------------------------------------ event worker

    def deliver(self, payload: dict) -> None:
        """Listener callback: queue one verified webhook payload for the worker."""
        if self._events is None:  # never connected, or disconnected
            log.warning("linear: webhook dropped, adapter not connected")
            return
        self._events.put_nowait(("event", payload))

    async def _run_worker(self) -> None:
        events = self._events
        assert events is not None
        while True:
            kind, item = await events.get()
            try:
                if kind == "event":
                    await self.on_event(item)
                else:
                    await item()
            except Exception as exc:  # noqa: BLE001 - one bad event must not stop the worker
                log.error("linear: event processing failed: %s", type(exc).__name__)
                log.debug("linear: event processing traceback", exc_info=True)
            finally:
                events.task_done()

    def _submit(self, factory) -> bool:
        """Run ``factory()`` on the event worker (in order with webhooks); False if stopped."""
        if self._events is None:
            return False
        self._events.put_nowait(("call", factory))
        return True

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def wait_idle(self) -> None:
        """Wait until queued events, scheduled turn releases and turn tasks are done."""
        def pending() -> list[asyncio.Task]:  # heartbeats live as long as their turn
            beats = set(self.outbound.heartbeats.values())
            return [t for t in self._tasks if not t.done() and t not in beats]

        for _ in range(1000):
            await asyncio.sleep(0)
            if self._events is not None:
                await self._events.join()
            waiting = pending()
            if waiting or self.turns.draining:  # draining: waiting for the base task to end
                await asyncio.gather(*waiting, asyncio.sleep(0.01), return_exceptions=True)
                continue
            await asyncio.sleep(0)
            if not pending() and (self._events is None or self._events.empty()):
                return

    async def on_event(self, event: dict) -> None:
        """Route one webhook payload and execute its decisions in order."""
        if self._router_ctx is None:
            log.warning("linear: event dropped, adapter not connected")
            return
        log.debug("linear event type=%s action=%s webhookId=%s",
                  event.get("type"), event.get("action"), event.get("webhookId"))
        for decision in await route(event, self._router_ctx):
            await self._execute(decision, event)

    async def _execute(self, d, event: dict) -> None:
        store = self._store
        assert store is not None
        if isinstance(d, StartTurn):
            await self._enqueue_turn(d, human=human_creator(event))
        elif isinstance(d, AddContext):
            store.add_context(list(d.items))
        elif isinstance(d, SetMode):
            before = store.ticket(d.issue_id)
            store.set_mode(d.issue_id, d.mode, d.generation)  # type: ignore[arg-type]
            after = store.ticket(d.issue_id)
            if d.mode == "untouched" or (before is not None and after is not None
                                         and before.generation != after.generation):
                self.opener.drop_pending(store.controls_for_issue(d.issue_id))
        elif isinstance(d, ResolveControl):
            await self.opener.resolve_control(d)
        elif isinstance(d, SetTitle):  # RET-308 §2: spawned; waits (bounded) for the turn's ack
            if self._client is not None:
                ack = self.turns.ack_for(d.agent_session_id)  # the preceding StartTurn's
                self._spawn(write_session_title(self._client, d.agent_session_id, d.text, ack))
        elif isinstance(d, LinkPR):
            self._link_pr(d)
        elif isinstance(d, Interrupt):
            sid = d.agent_session_id
            if d.only_if_busy and not self.turns.has_work(sid):
                log.debug("linear: un-delegation: session %s idle, nothing to stop", sid)
                return  # RET-308 §5.2: an idle session gets no "Stopped."
            # Drop pending questions first: the stop's own response must not re-post them.
            self.opener.drop_pending(self._session_controls(sid))
            if not d.quiet:
                # R21: Linear's stop signal (or any other stop) gets the reply: a quiet
                # un-delegation stop still pending is answered after all.
                self.outbound.quiet_stop.pop(sid, None)
            elif not self.turns.loud_stop_pending(sid):
                # Before interrupting, so the gateway-stop completion sees it. A stop signal
                # already pending (it came first) keeps its answer.
                self.outbound.quiet_stop.add(sid)
            self.turns.interrupt(sid, quiet=d.quiet)
        elif isinstance(d, Refuse):
            await self._post_ack(d.agent_session_id, renderer.error(d.text))
        elif isinstance(d, Reply):
            self.opener.cancel_delegation_timer(d.issue_id)
            self.opener.note_declined(d.issue_id)
            await self._post_ack(d.agent_session_id, renderer.response(d.text))
        elif isinstance(d, DocReply):  # spawned: the next event's ack is never held
            self._spawn(self._post_doc_reply(d))
        elif isinstance(d, AwaitDelegation):
            self.opener.await_delegation(d, event)
        elif isinstance(d, Fatal):
            await self._fatal(d.reason)
        elif isinstance(d, Ignore):
            log.debug("linear: ignored (%s)", d.reason)
        else:  # pragma: no cover - exhaustive over models.Decision
            log.warning("linear: unknown decision %s", type(d).__name__)

    def _link_pr(self, d: LinkPR) -> None:
        """RET-308 §3.2: put the PR on the ticket's newest delegation session (spawned,
        bounded, never raises) and, only if that session is already a superpowers session,
        rebuild its plan. The webhook never marks a session. No delegation session: no-op."""
        store = self._store
        if store is None or d.issue_id is None:  # RET-309: no ticket, no PR link
            return
        sid: str | None = None
        try:
            newest = store.newest_delegation_session(d.issue_id)
            if newest is None:
                return
            sid = newest.agent_session_id
            if self._client is not None:
                self._spawn(add_pr_link(self._client, sid, d.url))
            if store.is_superpowers(sid):
                self.plans.request(sid, d.issue_id)
        except Exception as exc:  # noqa: BLE001 - a presentation write never fails an event
            if sid is not None:
                log.warning("linear: PR link for session %s failed: %s", sid,
                            type(exc).__name__)
            else:
                log.warning("linear: PR link for issue %s failed before its session was "
                            "known (session lookup): %s", d.issue_id, type(exc).__name__)

    def _session_controls(self, agent_session_id: str) -> list:
        store = self._store
        session = store.session(agent_session_id) if store is not None else None
        if store is None or session is None:
            return []
        if session.issue_id is None:  # RET-309: a chat has no ticket to fan out over
            return store.controls_for_session(agent_session_id)
        return [r for r in store.controls_for_issue(session.issue_id)
                if r.agent_session_id == agent_session_id]

    # ------------------------------------------------------------ turn engine glue

    async def _enqueue_turn(self, d: StartTurn, *, human: bool = False) -> asyncio.Task:
        if d.issue_id is not None:  # RET-309: a chat has no delegation timer
            self.opener.cancel_delegation_timer(d.issue_id)
        self.outbound.quiet_stop.pop(d.agent_session_id, None)  # R21: a new turn is answered
        task = self.turns.enqueue(d, human=human)
        self._restore_plan(d.agent_session_id, d.issue_id)
        return task

    def _restore_plan(self, sid: str, issue_id: str | None) -> None:
        """Linear clears a session's plan when a human prompts it (live test, RET-321), so
        a superpowers session's checklist is rebuilt at the start of every turn, on the
        session's write queue. Never fails the turn. A chat (``issue_id`` None, RET-309)
        keeps its todo plan: the superpowers plan comes from a ticket."""
        if issue_id is None:
            return
        store = self._store
        try:
            if store is not None and store.is_superpowers(sid):
                self.plans.request(sid, issue_id)
        except Exception as exc:  # noqa: BLE001 - a presentation write never fails a turn
            log.warning("linear: plan rebuild for session %s failed: %s", sid,
                        type(exc).__name__)

    async def _post_ack(self, sid: str, content: dict, **kw) -> bool:
        return bool(self._ack_writer) and await self._ack_writer.post(sid, content, **kw)

    async def _post_response(self, sid: str, content: dict, **kw) -> bool:
        return bool(self._writer) and await self._writer.post(sid, content, **kw)

    def _base_session_key(self, event: MessageEvent) -> str | None:
        with contextlib.suppress(Exception):  # unknown key: _base_owns assumes yes (watchdog)
            return self._event_session_key(event)
        return None

    def _base_owns(self, session_key: str | None) -> bool:
        """True while the base holds a guard or a live processing task for ``session_key``."""
        if session_key is None:
            return True
        task = getattr(self, "_session_tasks", {}).get(session_key)
        return (session_key in getattr(self, "_active_sessions", {})
                or (task is not None and not task.done()))

    async def on_processing_start(self, event: MessageEvent) -> None:
        try:
            await super().on_processing_start(event)
        finally:
            self.turns.mark_admitted(event.message_id)
            self.outbound.start_heartbeat(event.message_id)

    async def on_processing_complete(self, event: MessageEvent, outcome: ProcessingOutcome) -> None:
        found = self.turns.find(event.message_id)
        try:
            await super().on_processing_complete(event, outcome)
            self.turns.record_outcome(found, outcome)
        finally:
            try:
                self.outbound.turn_finished(found, outcome)  # stop reply, fallback, heartbeat
            finally:
                self.turns.complete(found)  # releases after this base task ends (Q5)

    async def _fatal(self, reason: str) -> None:
        log.error("linear: fatal: %s", reason)
        self._set_fatal_error("linear_fatal", reason, retryable=False)
        self._unregister()
        await self._notify_fatal_error()


__all__ = ["ADAPTERS", "LinearAdapter", "QUEUED_ACK", "set_config_getter", "snapshot_block"]
