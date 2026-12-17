"""``linear_download`` (RET-311 spec §2; RET-351): fetch a Linear upload the agent found
through an API read (a description, comment, document or attachment) as the Linear app.

- The one argument is ``url``; any other key is ``BAD_ARGS``. A URL that is not
  ``https://uploads.linear.app/…`` (``uploads.is_upload_url``) is ``BAD_URL`` with a message
  naming the host, before anything is fetched. A signed URL is fetched unsigned (the query
  is dropped; the app token authenticates).
- The download is ``uploads.fetch`` (spec §1.2: app token, no redirects, Hermes's inbound
  media cap, Hermes's media cache). Its ``UploadError`` becomes ``{"ok": false, "error":
  code, "message": reason}``.
- A read: ungated, so it works in every session kind and outside Linear, even when
  ``outside_session_writes`` is ``deny``, and it never stores an approval request.

Like ``tools_project``, this module registers itself at its end (Ruling R3).
"""

from __future__ import annotations

from typing import Callable

from . import agent_tools, uploads
from .agent_tools import ToolContext, _Refusal

#: The tool bridge waits this long: one upload GET (``UPLOAD_TIMEOUT_S``) plus the cache write.
DOWNLOAD_TIMEOUT_S = uploads.UPLOAD_TIMEOUT_S + 15.0

BAD_URL_MESSAGE = f"only https://{uploads.UPLOAD_HOST}/ links can be downloaded"


def _parse(args: dict) -> dict:
    if set(args) - {"url"}:
        raise _Refusal("BAD_ARGS")
    url = agent_tools._req_str(args, "url").strip()
    if not uploads.is_upload_url(url):
        raise _Refusal("BAD_URL", {"message": BAD_URL_MESSAGE})
    return {"url": uploads.unsigned(url)}


async def _download(ctx: ToolContext, p: dict) -> dict:
    try:
        got = await uploads.fetch(ctx.client, uploads.Upload(url=p["url"]))
    except uploads.UploadError as exc:
        raise _Refusal(exc.code, {"message": exc.reason}) from None
    return {"ok": True, "path": got.path, "name": got.name, "mime": got.mime, "size": got.size}


linear_download = agent_tools._tool(_parse, _download, timeout_s=DOWNLOAD_TIMEOUT_S)


SCHEMAS: dict[str, dict] = {
    "linear_download": {
        "name": "linear_download",
        "description": (
            "Download a Linear upload (an uploads.linear.app link from a description, "
            "comment, document or attachment) as the Linear app and return a local path; "
            "open it with read_file or vision. Other hosts are refused (BAD_URL)."),
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": (
                "The https://uploads.linear.app/... link, signed or not.")},
        }, "required": ["url"]},
    },
}

HANDLERS: dict[str, Callable[..., dict]] = {"linear_download": linear_download}

# Register with ``agent_tools`` (Ruling R3). ``update`` keeps the placeholder slot, so the
# roster order does not depend on which module was imported first.
agent_tools.TOOL_SCHEMAS.update(SCHEMAS)
agent_tools.TOOL_HANDLERS.update(HANDLERS)
for _tool_name, _handler in HANDLERS.items():
    setattr(agent_tools, _tool_name, _handler)
