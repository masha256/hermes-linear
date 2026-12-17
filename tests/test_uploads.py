"""Tests for hermes_linear.uploads (spec §1.1 parsing, §1.2 fetching)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from gateway.platforms import base as gw_base
from gateway.platforms.base import CachedMedia

from fake_linear import FakeLinear, Resp
from hermes_linear import uploads
from hermes_linear.linear_client import LinearClient
from hermes_linear.uploads import Fetched, Upload, UploadError

PDF_NAME = "Highlife Collection 2023 Owner's Manual.pdf"
PDF_URL = "https://uploads.linear.app/o/pdf/file"


def _image(src: str, title: str | None = None, attrs: str = "") -> str:
    a = {"src": src, "width": 10, "height": 10}
    if title is not None:
        a["title"] = title
    return f'<linear-image{attrs}>{json.dumps({"type": "image", "attrs": a})}</linear-image>'


def _embed(**fields) -> str:
    body = {"uploadState": "finished", "uploadId": None, "displayWidth": None, **fields}
    return f'<linear-embed node-type="file">{json.dumps(body)}</linear-embed>'


# -- find ------------------------------------------------------------------


def test_find_linear_image():
    src = "https://uploads.linear.app/o/a/b?signature=x"
    expected = [Upload(url="https://uploads.linear.app/o/a/b", name="Shot.jpg")]
    assert uploads.find(f"look:\n{_image(src, 'Shot.jpg')}\nthanks") == expected
    assert uploads.find(_image(src, "Shot.jpg", attrs=' quality="preview"')) == expected


def test_find_linear_image_without_title_has_no_name():
    assert uploads.find(_image("https://uploads.linear.app/o/a/b")) == [
        Upload(url="https://uploads.linear.app/o/a/b")]


def test_find_linear_embed_file():
    text = _embed(href=f"{PDF_URL}?signature=eyJ.x.y", name=PDF_NAME, size=3425496,
                  mimetype="application/pdf")
    assert uploads.find(f"see {text}") == [
        Upload(url=PDF_URL, name=PDF_NAME, size=3425496, mime="application/pdf")]


def test_find_skips_unfinished_and_malformed():
    text = "\n".join([
        _embed(href="https://uploads.linear.app/o/up/x", name="x.pdf", uploadState="uploading"),
        "<linear-image>{not json</linear-image>",
        '<linear-embed node-type="file">[1, 2]</linear-embed>',
        _image("https://uploads.linear.app/o/ok/y", "y.png"),
    ])
    assert uploads.find(text) == [Upload(url="https://uploads.linear.app/o/ok/y", name="y.png")]


def test_find_markdown_links():
    text = ("[notes.txt](https://uploads.linear.app/o/c/d) and "
            "![](https://uploads.linear.app/o/e/f)")
    assert uploads.find(text) == [
        Upload(url="https://uploads.linear.app/o/c/d", name="notes.txt"),
        Upload(url="https://uploads.linear.app/o/e/f"),
    ]


def test_find_dedupes_by_unsigned_url():
    text = (_embed(href=f"{PDF_URL}?signature=s", name=PDF_NAME, size=1, mimetype="application/pdf")
            + f"\nalso [manual]({PDF_URL})")
    assert uploads.find(text) == [Upload(url=PDF_URL, name=PDF_NAME, size=1, mime="application/pdf")]


def test_find_keeps_first_occurrence_order_across_forms():
    text = ("[a](https://uploads.linear.app/o/1) "
            + _image("https://uploads.linear.app/o/2", "b.png")
            + " [c](https://uploads.linear.app/o/3)")
    assert [u.url.rsplit("/", 1)[1] for u in uploads.find(text)] == ["1", "2", "3"]


def test_is_upload_url_rejects_lookalikes():
    assert uploads.is_upload_url("https://uploads.linear.app/x")
    for bad in ["http://uploads.linear.app/x", "https://uploads.linear.app.evil.com/x",
                "https://evil.com/uploads.linear.app/x", "https://u@uploads.linear.app/x",
                "https://uploads.linear.app:8443/x", "", "ftp://uploads.linear.app/x"]:
        assert not uploads.is_upload_url(bad), bad
    text = (_image("https://evil.com/a.png", "a.png")
            + _embed(href="https://uploads.linear.app.evil.com/f", name="f")
            + "[x](https://evil.com/uploads.linear.app/x)")
    assert uploads.find(text) == []


def test_unsigned_drops_query_and_fragment():
    assert uploads.unsigned("https://uploads.linear.app/o/a?signature=x#f") == \
        "https://uploads.linear.app/o/a"


def test_strip_elements():
    text = ('<issue identifier="X-1">\n<title>T</title>\nbody\n</issue>\n'
            "<guidance>\nbe nice\n</guidance>\n"
            "<user-request>please</user-request>")
    out = uploads.strip_elements(text, "issue", "guidance")
    assert "<issue" not in out and "<guidance" not in out and "be nice" not in out
    assert "<user-request>please</user-request>" in out


def test_strip_elements_leaves_hyphenated_tags():
    text = "<issue-ref x>keep</issue-ref> user text <issue>d</issue> tail"
    assert uploads.strip_elements(text, "issue") == \
        "<issue-ref x>keep</issue-ref> user text  tail"


# -- fetch -----------------------------------------------------------------

PDF = b"%PDF-1.7 test body"
PDF_HEADERS = {"Content-Type": "application/pdf; charset=binary",
               "Content-Disposition": "inline; filename=\"manual.pdf\"; "
                                      "filename*=UTF-8''Owner%27s%20Manual.pdf"}


@pytest.fixture
async def fake():
    f = FakeLinear()
    await f.start()
    yield f
    await f.close()


@pytest.fixture
async def client(fake):
    c = LinearClient("cid", lambda: "s3cret", base_url=fake.url, upload_base=f"{fake.url}/uploads")
    yield c
    await c.close()


@pytest.fixture
def cached(monkeypatch, tmp_path):
    """``cache_media_bytes_async`` writing into ``tmp_path``; records its calls."""
    calls: list[dict] = []

    async def cache(data, *, filename="", mime_type="", default_kind=None):
        calls.append({"data": data, "filename": filename, "mime_type": mime_type})
        path = tmp_path / (filename or "file")
        path.write_bytes(data)
        return CachedMedia(str(path), mime_type or "application/octet-stream", "document",
                           filename)

    monkeypatch.setattr(uploads, "cache_media_bytes_async", cache)
    return calls


def _cap(monkeypatch, n: int) -> None:
    monkeypatch.setattr(uploads, "get_inbound_media_max_bytes", lambda: n)
    monkeypatch.setattr(gw_base, "get_inbound_media_max_bytes", lambda: n)


async def _fails(client, upload: Upload, code: str) -> UploadError:
    with pytest.raises(UploadError) as ei:
        await uploads.fetch(client, upload)
    assert ei.value.code == code
    return ei.value


async def test_fetch_drops_signature_and_sends_bearer(fake, client, cached):
    fake.uploads["o/a/b"] = (PDF, PDF_HEADERS)
    got = await uploads.fetch(client, Upload(url="https://uploads.linear.app/o/a/b"))
    (call,) = fake.download_calls()
    assert call.path == "/uploads/o/a/b"
    assert call.bearer == "tok-1"
    assert call.headers["User-Agent"].startswith("hermes-linear/")
    assert got == Fetched(path=got.path, name="Owner's Manual.pdf", mime="application/pdf",
                          size=len(PDF))
    assert Path(got.path).read_bytes() == PDF
    assert cached == [{"data": PDF, "filename": "Owner's Manual.pdf",
                       "mime_type": "application/pdf"}]


async def test_fetch_upload_returns_bytes_type_and_name(fake, client):
    fake.uploads["o/a/b"] = (PDF, PDF_HEADERS)
    assert await client.fetch_upload("https://uploads.linear.app/o/a/b?signature=x") == (
        PDF, "application/pdf", "Owner's Manual.pdf")
    assert fake.download_calls()[0].path == "/uploads/o/a/b"


async def test_fetch_tag_name_and_response_mime_win(fake, client, cached):
    fake.uploads["o/a/b"] = (PDF, PDF_HEADERS)
    got = await uploads.fetch(client, Upload(url="https://uploads.linear.app/o/a/b",
                                             name="tag.pdf", mime="text/plain"))
    assert (got.name, got.mime) == ("tag.pdf", "application/pdf")


async def test_fetch_tag_mime_when_response_has_none(fake, client, cached):
    fake.uploads["o/a/b"] = Resp(200, b"x", {"Content-Type": ""})
    await uploads.fetch(client, Upload(url="https://uploads.linear.app/o/a/b", mime="text/plain"))
    assert cached[0]["mime_type"] == "text/plain"


async def test_fetch_renews_once_on_401(fake, client, cached):
    fake.uploads["o/a/b"] = (PDF, PDF_HEADERS)
    await client.token()
    fake.reject_tokens = {"tok-1"}
    got = await uploads.fetch(client, Upload(url="https://uploads.linear.app/o/a/b"))
    assert got.size == len(PDF)
    assert len(fake.token_calls()) == 2
    assert [c.bearer for c in fake.download_calls()] == ["tok-1", "tok-2"]

    fake.reject_tokens = {"tok-2", "tok-3"}
    err = await _fails(client, Upload(url="https://uploads.linear.app/o/a/b"), "DOWNLOAD_FAILED")
    assert err.reason == "HTTP 401"
    assert len(fake.token_calls()) == 3


async def test_fetch_never_follows_redirects(fake, client, cached):
    fake.uploads["o/a/b"] = Resp(302, b"", {"Location": "https://evil.example/"})
    err = await _fails(client, Upload(url="https://uploads.linear.app/o/a/b"), "DOWNLOAD_FAILED")
    assert err.reason == "HTTP 302"
    assert len(fake.download_calls()) == 1


async def test_fetch_http_error(fake, client, cached):
    err = await _fails(client, Upload(url="https://uploads.linear.app/o/missing"),
                       "DOWNLOAD_FAILED")
    assert err.reason == "HTTP 404"
    assert cached == []


async def test_fetch_size_precheck(fake, client, cached, monkeypatch):
    _cap(monkeypatch, 100)
    fake.uploads["o/a/b"] = (b"x" * 200, {})
    err = await _fails(client, Upload(url="https://uploads.linear.app/o/a/b", size=200),
                       "TOO_LARGE")
    assert "200" in err.reason and "100" in err.reason
    assert err.reason.startswith("too large (")
    assert fake.calls == []


async def test_fetch_size_reason_in_mb(fake, client, cached, monkeypatch):
    _cap(monkeypatch, 128 * 1024 * 1024)
    err = await _fails(client, Upload(url="https://uploads.linear.app/o/a/b",
                                      size=300 * 1024 * 1024), "TOO_LARGE")
    assert err.reason == "too large (300 MB > 128 MB)"


async def test_fetch_no_cap_skips_precheck(fake, client, cached, monkeypatch):
    _cap(monkeypatch, 0)
    fake.uploads["o/a/b"] = (b"x" * 300, {})
    got = await uploads.fetch(client, Upload(url="https://uploads.linear.app/o/a/b", size=10**12))
    assert got.size == 300


async def test_fetch_cap_during_read(fake, client, cached, monkeypatch):
    _cap(monkeypatch, 100)
    fake.uploads["o/a/b"] = (b"x" * 300, {})
    err = await _fails(client, Upload(url="https://uploads.linear.app/o/a/b"), "TOO_LARGE")
    assert err.reason.startswith("too large (")
    assert cached == []


async def test_fetch_cap_on_declared_length(fake, client, cached, monkeypatch):
    _cap(monkeypatch, 100)
    fake.uploads["o/a/b"] = (b"x" * 300, {"Content-Length": "300"})
    err = await _fails(client, Upload(url="https://uploads.linear.app/o/a/b"), "TOO_LARGE")
    assert err.reason == "too large (300 bytes > 100 bytes)"


async def test_fetch_name_fallbacks(fake, client, cached):
    fake.uploads["o/a/shot"] = (b"\xff\xd8", {
        "Content-Type": "image/jpeg",
        "Content-Disposition": "inline; filename*=UTF-8''Settings%20%E2%80%BA%20x.jpg"})
    got = await uploads.fetch(client, Upload(url="https://uploads.linear.app/o/a/shot"))
    assert got.name == "Settings \u203a x.jpg"

    fake.uploads["o/a/last seg.txt"] = (b"hi", {"Content-Type": "text/plain"})
    got = await uploads.fetch(client, Upload(url="https://uploads.linear.app/o/a/last%20seg.txt"))
    assert got.name == "last seg.txt"


async def test_fetch_unsupported(fake, client, monkeypatch):
    async def none(*a, **kw):
        return None

    monkeypatch.setattr(uploads, "cache_media_bytes_async", none)
    fake.uploads["o/a/b"] = (b"MZ", {"Content-Type": "application/x-msdownload"})
    err = await _fails(client, Upload(url="https://uploads.linear.app/o/a/b"), "UNSUPPORTED")
    assert err.reason == "unsupported file type"


async def test_fetch_bad_url(fake, client, cached):
    err = await _fails(client, Upload(url="https://evil.com/x"), "BAD_URL")
    assert err.reason
    with pytest.raises(UploadError) as ei:
        await client.fetch_upload("https://uploads.linear.app.evil.com/x")
    assert ei.value.code == "BAD_URL"
    assert fake.calls == []


async def test_fetch_timeout(fake, client, cached, monkeypatch):
    monkeypatch.setattr(uploads, "UPLOAD_TIMEOUT_S", 0.05)
    fake.uploads["o/a/b"] = Resp(200, b"x", {}, delay=1.0)
    err = await _fails(client, Upload(url="https://uploads.linear.app/o/a/b"), "DOWNLOAD_FAILED")
    assert err.reason == "timed out"


async def test_fetch_token_failure_is_download_failed(fake, client, cached):
    fake.token_responses = [Resp(500, {"error": "server_error"})]
    err = await _fails(client, Upload(url="https://uploads.linear.app/o/a/b"), "DOWNLOAD_FAILED")
    assert "s3cret" not in err.reason
    assert fake.download_calls() == []


def test_upload_error_shape():
    err = UploadError("TOO_LARGE", reason="too large (300 MB > 128 MB)")
    assert (err.code, err.reason, str(err)) == ("TOO_LARGE", "too large (300 MB > 128 MB)",
                                               "too large (300 MB > 128 MB)")
