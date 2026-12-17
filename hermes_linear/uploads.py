"""Files on Linear session messages (RET-311 spec §1.1, §1.2; RET-349).

- ``find(text)`` lists the uploads a message carries: ``<linear-image>`` and
  ``<linear-embed node-type="file">`` elements (JSON bodies) and Markdown links or images to
  ``https://uploads.linear.app/``. URLs are unsigned (query dropped), de-duplicated by URL in
  first-occurrence order; a malformed or unfinished element is skipped.
- ``is_upload_url`` admits only ``https://uploads.linear.app/…`` (no userinfo, no port).
- ``strip_elements`` removes whole elements (the router drops ``<issue>`` and ``<guidance>``
  before scanning).
- ``fetch(client, upload)`` downloads one upload with the app token
  (``LinearClient.fetch_upload``: unsigned URL, no redirects, ``UPLOAD_TIMEOUT_S``, read under
  Hermes's inbound media cap) and caches it through Hermes's media cache. Every failure is an
  ``UploadError`` whose ``reason`` is the text of the turn's failure line.

The parser does no I/O. This module never imports ``linear_client`` (which imports this
module for ``UploadError``, the URL checks and the size limits); ``fetch`` takes the client
as an argument.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from gateway.platforms.base import cache_media_bytes_async, get_inbound_media_max_bytes

log = logging.getLogger(__name__)

UPLOAD_HOST = "uploads.linear.app"
#: At most this many uploads are fetched for one turn (spec §1.3).
MAX_TURN_UPLOADS = 10
#: At most this many of a turn's uploads download at once: each is buffered in memory up to
#: Hermes's inbound media cap (final review).
UPLOAD_CONCURRENCY = 3
#: Total timeout of one upload GET, body included (spec §1.2).
UPLOAD_TIMEOUT_S = 60


@dataclass(frozen=True)
class Upload:
    """One file a message refers to. ``url`` is unsigned (no query, no fragment)."""

    url: str
    name: str | None = None
    size: int | None = None
    mime: str | None = None


@dataclass(frozen=True)
class Fetched:
    """A downloaded upload in Hermes's media cache."""

    path: str
    name: str
    mime: str
    size: int


#: ``UploadError.code`` values.
UPLOAD_ERROR_CODES = frozenset({"BAD_URL", "TOO_LARGE", "DOWNLOAD_FAILED", "UNSUPPORTED"})


class UploadError(Exception):
    """An upload not fetched. ``code`` is one of ``UPLOAD_ERROR_CODES``; ``reason`` is the
    human text of the failure line (``"HTTP 404"``, ``"too large (300 MB > 128 MB)"``)."""

    def __init__(self, code: str, reason: str = "") -> None:
        super().__init__(reason or code)
        self.code = code
        self.reason = reason or code


_MIB = 1_048_576


def _mb(n: int) -> str:
    """``n`` bytes for a failure line: whole MB (MiB, as Hermes's cap is set), or bytes
    under 1 MB."""
    return f"{n / _MIB:.0f} MB" if n >= _MIB else f"{n} bytes"


def declared_over_cap(headers: Any) -> int | None:
    """The response's ``Content-Length`` when it parses and exceeds the inbound media cap
    (so a read refused on the declared size names it), else None."""
    try:
        declared = int(headers.get("Content-Length") or "")
    except (TypeError, ValueError):
        return None
    cap = get_inbound_media_max_bytes()
    return declared if cap and declared > cap else None


def too_large(size: int | None = None) -> UploadError:
    """``TOO_LARGE`` against the current inbound media cap (``size`` when known)."""
    cap = get_inbound_media_max_bytes()
    return UploadError("TOO_LARGE", f"too large ({_mb(size)} > {_mb(cap)})" if size is not None
                       else f"too large (over {_mb(cap)})")


_IMAGE_RE = re.compile(r"<linear-image\b[^>]*>(.*?)</linear-image>", re.DOTALL)
_EMBED_RE = re.compile(r'<linear-embed\b[^>]*node-type="file"[^>]*>(.*?)</linear-embed>', re.DOTALL)
_MD_RE = re.compile(r"!?\[([^\]]*)\]\((https://uploads\.linear\.app/[^)\s]+)\)")


def is_upload_url(url: str) -> bool:
    """``https://uploads.linear.app/…`` exactly: no other scheme or host, no userinfo, no port."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except (ValueError, TypeError):
        return False
    return (parts.scheme == "https" and parts.hostname == UPLOAD_HOST and port is None
            and parts.username is None and parts.password is None)


def unsigned(url: str) -> str:
    """``url`` without its query string (the ``signature``) and fragment."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) and v else None


def _json(raw: str, tag: str) -> dict | None:
    try:
        body = json.loads(raw)
    except ValueError:
        log.debug("linear: skipping %s with malformed JSON", tag)
        return None
    if not isinstance(body, dict):
        log.debug("linear: skipping %s whose JSON is not an object", tag)
        return None
    return body


def _image(raw: str) -> Upload | None:
    body = _json(raw, "linear-image")
    attrs = body.get("attrs") if body else None
    if not isinstance(attrs, dict) or not _str(attrs.get("src")):
        return None
    return Upload(url=attrs["src"], name=_str(attrs.get("title")))


def _embed(raw: str) -> Upload | None:
    body = _json(raw, "linear-embed")
    if not body or not _str(body.get("href")):
        return None
    if body.get("uploadState", "finished") != "finished":
        return None
    size = body.get("size")
    return Upload(url=body["href"], name=_str(body.get("name")),
                  size=size if isinstance(size, int) and not isinstance(size, bool) else None,
                  mime=_str(body.get("mimetype")))


def find(text: str) -> list[Upload]:
    """The uploads ``text`` refers to (spec §1.1), unsigned, de-duplicated by URL, in order."""
    found: list[tuple[int, Upload]] = []
    for m in _IMAGE_RE.finditer(text):
        if (up := _image(m.group(1))) is not None:
            found.append((m.start(), up))
    for m in _EMBED_RE.finditer(text):
        if (up := _embed(m.group(1))) is not None:
            found.append((m.start(), up))
    for m in _MD_RE.finditer(text):
        found.append((m.start(), Upload(url=m.group(2), name=m.group(1).strip() or None)))
    out: list[Upload] = []
    seen: set[str] = set()
    for _, up in sorted(found, key=lambda p: p[0]):
        if not is_upload_url(up.url):
            continue
        url = unsigned(up.url)
        if url in seen:
            continue
        seen.add(url)
        out.append(Upload(url=url, name=up.name, size=up.size, mime=up.mime))
    return out


def strip_elements(text: str, *names: str) -> str:
    """``text`` without any ``<name …>…</name>`` element of the given ``names``. The name must
    end the tag name (``<issue-ref>`` is not an ``issue`` element)."""
    for name in names:
        text = re.sub(rf"<{re.escape(name)}(?=[\s>/])[^>]*>.*?</{re.escape(name)}>", "", text,
                      flags=re.DOTALL)
    return text


def _last_segment(url: str) -> str:
    return unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]) or "file"


async def fetch(client: Any, upload: Upload) -> Fetched:
    """Download ``upload`` with ``client`` (a ``LinearClient``) into Hermes's media cache
    (spec §1.2). Raises ``UploadError``."""
    if not is_upload_url(upload.url):
        raise UploadError("BAD_URL", f"not a {UPLOAD_HOST} URL")
    cap = get_inbound_media_max_bytes()
    if cap and upload.size is not None and upload.size > cap:
        raise too_large(upload.size)
    data, content_type, filename = await client.fetch_upload(upload.url)
    name = upload.name or filename or _last_segment(upload.url)
    mime = content_type or upload.mime or ""
    cached = await cache_media_bytes_async(data, filename=name, mime_type=mime)
    if cached is None:
        raise UploadError("UNSUPPORTED", "unsupported file type")
    return Fetched(path=cached.path, name=name,
                   mime=cached.media_type or "application/octet-stream", size=len(data))
