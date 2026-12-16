"""RET-309 §5: the chat-context block (pure part: entry keys, selection, rendering)."""

from __future__ import annotations

import hashlib
import json

import pytest

from hermes_linear.chat_context import HEADER, entry_key, render, select_new


def _canon(entry) -> str:
    return json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)


def _raw_key(entry) -> str:
    return "raw:" + hashlib.sha1(_canon(entry).encode()).hexdigest()[:12]


def test_entry_keys():
    assert entry_key({"issueId": "i1"}) == "issue:i1"
    assert entry_key({"type": "issue", "id": "i2"}) == "issue:i2"
    assert entry_key({"projectId": "p1"}) == "project:p1"
    assert entry_key({"type": "project", "id": "p2"}) == "project:p2"
    other = {"type": "document", "id": "d1", "title": "Notes"}
    assert entry_key(other) == _raw_key(other)
    assert entry_key(other).startswith("raw:") and len(entry_key(other)) == len("raw:") + 12
    # A type without an id, and a non-dict entry, are raw too.
    assert entry_key({"type": "issue"}) == _raw_key({"type": "issue"})
    assert entry_key("x") == _raw_key("x")
    # The same dict in another key order gives the same raw key.
    reordered = {"title": "Notes", "id": "d1", "type": "document"}
    assert entry_key(reordered) == entry_key(other)


def test_render_known_entries():
    new = select_new([{"issueId": "i1"}, {"type": "project", "id": "p1"}], set())[0]
    issues = {"i1": {"id": "i1", "identifier": "RET-12", "title": "Fix login",
                     "state": "In Progress", "url": "https://x/RET-12"}}
    projects = {"p1": {"id": "p1", "name": "hermes-linear", "status": "Started",
                       "url": "https://x/p"}}
    assert render(new, issues, projects, 0) == "\n".join([
        "Chat context (attached in Linear):",
        "- Issue RET-12 · Fix login · In Progress · https://x/RET-12",
        "- Project hermes-linear · Started · https://x/p",
    ])
    assert HEADER == "Chat context (attached in Linear):"


def test_unreadable_id():
    new, _ = select_new([{"issueId": "i9"}, {"projectId": "p9"}], set())
    assert render(new, {}, {}, 0).splitlines()[1:] == [
        "- Issue i9 (not readable)", "- Project p9 (not readable)"]


def test_unknown_entry_raw_json_capped():
    entry = {"type": "blob", "data": "a" * 5_000}
    new, _ = select_new([entry], set())
    line = render(new, {}, {}, 0).splitlines()[1]
    assert line == "- Other: " + _canon(entry)[:2_000] + "…"
    small = {"type": "x"}
    new, _ = select_new([small], set())
    assert render(new, {}, {}, 0).splitlines()[1] == '- Other: {"type":"x"}'


def test_over_limit():
    context = [{"issueId": f"i{n}"} for n in range(25)]
    new, more = select_new(context, set())
    assert more == 5
    assert [k for k, _ in new] == [f"issue:i{n}" for n in range(20)]
    lines = render(new, {}, {}, more).splitlines()
    assert lines[0] == HEADER
    assert len(lines) == 1 + 20 + 1
    assert lines[-1] == "(5 more not shown)"


@pytest.mark.parametrize("context", [None, {}, "x"])
def test_context_not_a_list(context):
    new, more = select_new(context, set())
    assert (new, more) == ([], 0)
    assert render(new, {}, {}, more) == ""


def test_dedup():
    context = [{"issueId": "i1"}, {"projectId": "p1"}, {"issueId": "i2"}, {"issueId": "i2"}]
    new, more = select_new(context, {"issue:i1", "project:p1"})
    assert [k for k, _ in new] == ["issue:i2"] and more == 0
    assert select_new(context, {"issue:i1", "project:p1", "issue:i2"}) == ([], 0)
