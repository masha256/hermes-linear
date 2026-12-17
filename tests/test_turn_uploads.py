"""RET-311 §1.3, §1.4 (RET-350): a turn's uploads are fetched at hand-off, after the ack,
and reach the gateway as ``MessageEvent`` media; failures become lines above the text.

The engine is built directly with stub callables: ``handle_message`` records the event,
``fetch_upload`` (Ruling R1) replaces the download. One test leaves ``fetch_upload`` unset
and patches ``uploads.fetch`` to check the default goes through the engine's Linear client.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

from gateway.platforms.event import MessageType
from hermes_linear import uploads
from hermes_linear.models import StartTurn
from hermes_linear.store import Store
from hermes_linear.turns import TurnEngine
from hermes_linear.uploads import Fetched, Upload, UploadError

SID = "sess-1"
ACT = "act-1"
MID = f"{SID}:{ACT}"


def _up(name: str | None, path: str = "") -> Upload:
    return Upload(url=f"https://uploads.linear.app/w/{path or name}", name=name)


class Harness:
    def __init__(self, fetch=None, *, ack_delay: float = 0.0, client=None):
        self.store = Store.open(":memory:")
        self.events: list = []
        self.ack_delay = ack_delay
        kw = {} if fetch is None else {"fetch_upload": fetch}
        self.engine = TurnEngine(
            handle_message=self._handle,
            build_source=lambda **kw: SimpleNamespace(**kw),
            spawn=lambda coro: asyncio.get_running_loop().create_task(coro),
            store=lambda: self.store,
            post_ack=self._ack,
            post_response=self._noop,
            snapshot=self._none,
            auto_start=self._noop,
            session_key_of=lambda ev: "sk",
            base_owns=lambda sk: True,
            base_busy=lambda sk: False,
            linear=lambda: client,
            **kw,
        )

    async def _handle(self, event):
        self.events.append(event)

    async def _ack(self, *args, **kw):
        if self.ack_delay:
            await asyncio.sleep(self.ack_delay)

    async def _noop(self, *args, **kw):
        return None

    async def _none(self, *args, **kw):
        return None

    async def run(self, ups: list[Upload], text: str = "[hdr]\n\nbody"):
        # A mention-thread turn: no ticket digest, snapshot or chat context in the way.
        d = StartTurn(agent_session_id=SID, activity_id=ACT, issue_id="iss", chat_id="iss",
                      thread_id=SID, user_id="u", user_name="Ann", text=text,
                      first_turn=False, ack="On it", uploads=tuple(ups))
        self.engine.enqueue(d)
        turn = self.engine.inflight[("iss", SID)]
        self.turn = turn
        await turn.task
        self.engine.reset()
        self.store.close()
        (event,) = self.events
        return event


def _fetcher(results: dict, calls: list | None = None):
    """A ``fetch_upload`` stub: ``results[name]`` is a ``Fetched`` or an exception."""
    async def fetch(up: Upload) -> Fetched:
        if calls is not None:
            calls.append(up)
        res = results[up.name or up.url]
        if isinstance(res, BaseException):
            raise res
        return res
    return fetch


P1 = Fetched(path="/cache/a.pdf", name="a.pdf", mime="application/pdf", size=3)
P2 = Fetched(path="/cache/b.jpg", name="b.jpg", mime="image/jpeg", size=4)


async def test_hand_off_sets_media_lists(caplog):
    h = Harness(_fetcher({"a.pdf": P1, "b.jpg": P2}))
    with caplog.at_level(logging.INFO, logger="hermes_linear.turns"):
        ev = await h.run([_up("a.pdf"), _up("b.jpg")])
    assert ev.media_urls == ["/cache/a.pdf", "/cache/b.jpg"]
    assert ev.media_types == ["application/pdf", "image/jpeg"]
    assert ev.media_filenames == ["a.pdf", "b.jpg"]
    assert ev.message_type == MessageType.TEXT
    assert ev.text == "[hdr]\n\nbody"
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert f"linear: turn {MID}: 2 files attached, 0 not downloaded" in msgs


async def test_hand_off_failure_line(caplog):
    err = UploadError("TOO_LARGE", reason="too large (300 MB > 128 MB)")
    h = Harness(_fetcher({"x.pdf": err, "b.jpg": P2}))
    with caplog.at_level(logging.INFO, logger="hermes_linear.turns"):
        ev = await h.run([_up("x.pdf"), _up("b.jpg")])
    assert ev.text.startswith(
        '[Linear file "x.pdf" not downloaded: too large (300 MB > 128 MB)]')
    assert ev.text.endswith("[hdr]\n\nbody")
    assert ev.media_urls == ["/cache/b.jpg"]
    assert ev.media_filenames == ["b.jpg"]
    msgs = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert f"linear: turn {MID}: 1 files attached, 1 not downloaded" in msgs
    assert (f'linear: turn {MID}: file "x.pdf" not downloaded: too large (300 MB > 128 MB)'
            in msgs)
    assert not any("uploads.linear.app" in m for m in msgs)


async def test_hand_off_caps_ten():
    calls: list = []
    ups = [_up(f"f{i}.txt") for i in range(12)]
    results = {u.name: Fetched(path=f"/c/{u.name}", name=u.name, mime="text/plain", size=1)
               for u in ups}
    h = Harness(_fetcher(results, calls))
    ev = await h.run(ups)
    assert [c.name for c in calls] == [f"f{i}.txt" for i in range(10)]
    assert len(ev.media_urls) == 10
    assert "[2 more Linear files not downloaded: at most 10 per message]" in ev.text
    assert ev.text.endswith("[hdr]\n\nbody")


async def test_fetch_after_ack():
    seen: list = []
    holder: list[Harness] = []

    async def fetch(up):
        seen.append(holder[0].turn.ack.done())
        return P1

    h = Harness(fetch, ack_delay=0.05)
    holder.append(h)
    await h.run([_up("a.pdf")])
    assert seen == [True]


async def test_failure_name_falls_back_to_url_segment():
    up = Upload(url="https://uploads.linear.app/w/abc/report%20v2.pdf")
    h = Harness(_fetcher({up.url: UploadError("DOWNLOAD_FAILED", "HTTP 404")}))
    ev = await h.run([up])
    assert ev.text.startswith('[Linear file "report v2.pdf" not downloaded: HTTP 404]')
    assert ev.media_urls == []


async def test_unexpected_fetch_error_is_download_failed(caplog):
    h = Harness(_fetcher({"a.pdf": RuntimeError("secret detail"), "b.jpg": P2}))
    with caplog.at_level(logging.INFO, logger="hermes_linear.turns"):
        ev = await h.run([_up("a.pdf"), _up("b.jpg")])
    assert ev.text.startswith('[Linear file "a.pdf" not downloaded: download failed '
                              "(RuntimeError)]")
    assert ev.media_urls == ["/cache/b.jpg"]
    warns = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("RuntimeError" in w for w in warns)
    assert not any("secret detail" in r.getMessage() for r in caplog.records)


async def test_no_uploads_no_fetch(caplog):
    calls: list = []
    h = Harness(_fetcher({}, calls))
    with caplog.at_level(logging.INFO, logger="hermes_linear.turns"):
        ev = await h.run([])
    assert calls == [] and ev.media_urls == [] and ev.media_types == []
    assert ev.text == "[hdr]\n\nbody"
    assert not [r for r in caplog.records if "files attached" in r.getMessage()]


async def test_default_fetch_uses_engine_linear_client(monkeypatch):
    client = object()
    got: list = []

    async def fake_fetch(c, up):
        got.append((c, up))
        return P1

    monkeypatch.setattr(uploads, "fetch", fake_fetch)
    h = Harness(client=client)
    ev = await h.run([_up("a.pdf")])
    assert got == [(client, _up("a.pdf"))]
    assert ev.media_urls == ["/cache/a.pdf"]


async def test_stop_during_fetch_cancels_download_and_hand_off():
    started = asyncio.Event()
    cancelled: list = []

    async def fetch(up):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(up.name)
            raise
        return P1

    h = Harness(fetch)
    d = StartTurn(agent_session_id=SID, activity_id=ACT, issue_id="iss", chat_id="iss",
                  thread_id=SID, user_id="u", user_name="Ann", text="t", first_turn=False,
                  ack="On it", uploads=(_up("a.pdf"),))
    h.engine.enqueue(d)
    turn = h.engine.inflight[("iss", SID)]
    await started.wait()
    h.engine.interrupt(SID)
    await asyncio.gather(turn.task, return_exceptions=True)
    assert cancelled == ["a.pdf"] and h.events == []
    h.engine.reset()
    h.store.close()


async def test_failure_lines_keep_upload_order():
    h = Harness(_fetcher({"a.pdf": UploadError("BAD_URL", "bad"),
                          "b.pdf": UploadError("UNSUPPORTED", "unsupported file type")}))
    ev = await h.run([_up("a.pdf"), _up("b.pdf")])
    assert ev.text.startswith('[Linear file "a.pdf" not downloaded: bad]\n'
                              '[Linear file "b.pdf" not downloaded: unsupported file type]\n\n')


async def test_fetches_bounded_but_concurrent():
    """Final review: at most ``UPLOAD_CONCURRENCY`` downloads are in flight at once (each
    buffers up to the cap), still more than one, and results keep upload order."""
    assert uploads.UPLOAD_CONCURRENCY == 3
    live = 0
    peak = 0

    async def fetch(up):
        nonlocal live, peak
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0.01)
        live -= 1
        return Fetched(path=f"/cache/{up.name}", name=up.name, mime="text/plain", size=1)

    names = [f"f{i}.txt" for i in range(6)]
    ev = await Harness(fetch).run([_up(n) for n in names])
    assert peak == 3
    assert ev.media_filenames == names
