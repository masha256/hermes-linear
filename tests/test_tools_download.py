"""linear_download (RET-311 spec §2; RET-351) through the real registry.

``uploads.fetch`` is replaced by a stub (``fetched``) that records each ``(client, Upload)``
and returns a ``Fetched`` or raises the ``UploadError`` it was given: no network.
"""

from __future__ import annotations

import dataclasses

import pytest

from fake_workspace import FakeWorkspace
from test_agent_tools_generic import SELF, adapter, loop, pin_ctx  # noqa: F401

from hermes_linear import agent_tools, tool_approval, tools_download, uploads
from hermes_linear.agent_tools import TOOL_HANDLERS, TOOL_SCHEMAS
from hermes_linear.uploads import Fetched, Upload, UploadError

TOOL = "linear_download"
URL = "https://uploads.linear.app/org-1/file-2/shot.png"
OK = Fetched(path="/cache/img_abc.png", name="shot.png", mime="image/png", size=1234)


@pytest.fixture
def ws():
    w = FakeWorkspace()
    w.add_issue("RET-1", title="Session issue", uuid=SELF)
    return w


@pytest.fixture
def fetched(monkeypatch):
    """Stub ``uploads.fetch``: ``.calls`` lists ``(client, upload)``; ``.result`` is the
    ``Fetched`` to return or the exception to raise."""
    class Stub:
        calls: list = []
        result: object = OK

        async def __call__(self, client, upload):
            self.calls.append((client, upload))
            if isinstance(self.result, BaseException):
                raise self.result
            return self.result

    stub = Stub()
    stub.calls = []
    monkeypatch.setattr(uploads, "fetch", stub)
    return stub


def linear_download(args):
    return TOOL_HANDLERS[TOOL](args)


def test_schema_and_registration():
    s = TOOL_SCHEMAS[TOOL]
    assert s["name"] == TOOL
    assert s["description"] == (
        "Download a Linear upload (an uploads.linear.app link from a description, comment, "
        "document or attachment) as the Linear app and return a local path; open it with "
        "read_file or vision. Other hosts are refused (BAD_URL).")
    props = s["parameters"]["properties"]
    assert list(props) == ["url"] and props["url"]["type"] == "string"
    assert props["url"].get("description")
    assert s["parameters"]["required"] == ["url"]
    assert TOOL in TOOL_HANDLERS and agent_tools.linear_download is TOOL_HANDLERS[TOOL]
    assert tools_download.HANDLERS == {TOOL: TOOL_HANDLERS[TOOL]}
    assert TOOL in agent_tools.__all__
    assert TOOL not in tool_approval.GATED_TOOLS


def test_download_ok(pin_ctx, adapter, fetched):
    out = linear_download({"url": URL})
    assert out == {"ok": True, "path": "/cache/img_abc.png", "name": "shot.png",
                   "mime": "image/png", "size": 1234}
    assert fetched.calls == [(adapter.client, Upload(url=URL))]


def test_download_signed_url_ok(pin_ctx, adapter, fetched):
    signed = URL + "?signature=eyJhbGciOi.abc&expires=1"
    out = linear_download({"url": signed})
    assert out["ok"] is True, out
    assert fetched.calls == [(adapter.client, Upload(url=uploads.unsigned(signed)))]
    assert fetched.calls[0][1].url == URL


@pytest.mark.parametrize("url", [
    "https://example.com/x",
    "http://uploads.linear.app/org-1/file-2/shot.png",
    "https://uploads.linear.app.evil.com/x",
    "https://user@uploads.linear.app/x",
    "https://uploads.linear.app:8443/x",
])
def test_bad_url(pin_ctx, fetched, url):
    out = linear_download({"url": url})
    assert out["ok"] is False and out["error"] == "BAD_URL", out
    assert "uploads.linear.app" in out["message"]
    assert fetched.calls == []


@pytest.mark.parametrize("args", [
    {},
    {"url": None},
    {"url": ""},
    {"url": "   "},
    {"url": 7},
    {"url": URL, "name": "shot.png"},
    {"url": URL, "path": None},
])
def test_bad_args(pin_ctx, fetched, args):
    assert linear_download(args) == {"ok": False, "error": "BAD_ARGS"}
    assert fetched.calls == []


def test_bad_args_not_a_dict(pin_ctx, fetched):
    assert TOOL_HANDLERS[TOOL]("nope") == {"ok": False, "error": "BAD_ARGS"}
    assert fetched.calls == []


@pytest.mark.parametrize("code, reason", [
    ("TOO_LARGE", "too large (300 MB > 128 MB)"),
    ("DOWNLOAD_FAILED", "HTTP 404"),
    ("UNSUPPORTED", "unsupported file type"),
    ("BAD_URL", "not a uploads.linear.app URL"),
])
def test_failures_map(pin_ctx, fetched, code, reason):
    fetched.result = UploadError(code, reason)
    assert linear_download({"url": URL}) == {"ok": False, "error": code, "message": reason}
    assert len(fetched.calls) == 1


def test_works_outside_session(pin_ctx, adapter, fetched):
    """Off Linear (Slack, CLI, cron) the read runs, even with outside writes denied."""
    adapter._settings = dataclasses.replace(adapter._settings, outside_session_writes="deny")
    for kw in ({"linear": False}, {"linear": False, "outside": False}, {"chat": True}):
        pin_ctx(**kw)
        out = linear_download({"url": URL})
        assert out["ok"] is True and out["path"] == OK.path, (kw, out)
    assert len(fetched.calls) == 3
    assert adapter._store.conn.execute(
        "SELECT COUNT(*) FROM approval_requests").fetchone()[0] == 0


def test_not_connected(pin_ctx, adapter, fetched):
    pin_ctx(ad=None)
    assert linear_download({"url": URL}) == {"ok": False, "error": "NOT_CONNECTED"}
    assert fetched.calls == []
