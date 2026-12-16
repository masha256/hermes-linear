"""Tests for the context digest fold (spec §7.5)."""

from __future__ import annotations

from hermes_linear.constants import DIGEST_CAP_CHARS
from hermes_linear.digest import fold
from hermes_linear.models import ContextItem


def _item(field, old=None, new=None, *, kind="issue", actor="Mike Machado",
          at="2026-11-21T10:00:00Z", project=None, issue_id="ISS-1"):
    return ContextItem(issue_id=issue_id, kind=kind, field=field, old=old, new=new,
                       actor=actor, at=at, project=project)


def test_empty_none():
    assert fold([]) is None
    assert fold(()) is None


def test_header_and_line_format():
    items = [
        _item("state", "Todo", "In Progress"),
        _item("labels", None, "+Feature"),
        _item("status post", None, "On track, shipping Friday", kind="project",
              actor="Val", project="Valkyrie"),
    ]
    assert fold(items) == (
        "Since your last turn:\n"
        "- Status: Todo → In Progress (Mike Machado)\n"
        "- Labels: +Feature (Mike Machado)\n"
        '- [Project Valkyrie] status post: "On track, shipping Friday" (Val)'
    )


def test_other_shapes():
    items = [
        _item("assignee", None, "Ann"),
        _item("dueDate", "2026-11-01", "2026-12-01"),
        _item("description", None, "line one\nline two"),
        _item("comment", None, "hi\n\nthere", kind="comment", actor="Bob"),
        _item("reply", None, "ok", kind="comment", actor="Bob"),
        _item("link", None, "PR #4 https://x/4", kind="attachment"),
        _item("status", None, "Paused", kind="project", project="Valkyrie"),
    ]
    assert fold(items) == (
        "Since your last turn:\n"
        "- Assignee: Ann (Mike Machado)\n"
        "- Due Date: 2026-11-01 → 2026-12-01 (Mike Machado)\n"
        '- Description: "line one line two" (Mike Machado)\n'
        '- Comment: "hi there" (Bob)\n'
        '- Reply: "ok" (Bob)\n'
        "- Link: PR #4 https://x/4 (Mike Machado)\n"
        "- [Project Valkyrie] Status: Paused (Mike Machado)"
    )


def test_quoted_body_truncated_to_200():
    out = fold([_item("comment", None, "x" * 500, kind="comment")])
    line = out.splitlines()[1]
    assert line == '- Comment: "' + "x" * 199 + '…" (Mike Machado)'


def test_same_field_collapses_earliest_old_latest_new():
    items = [
        _item("state", "Todo", "In Progress", actor="A"),
        _item("priority", "Low", "High", actor="A"),
        _item("state", "In Progress", "In Review", actor="B"),
        _item("state", "In Review", "Done", actor="C"),
    ]
    assert fold(items) == (
        "Since your last turn:\n"
        "- Priority: Low → High (A)\n"
        "- Status: Todo → Done (C)"
    )


def test_collapse_key_includes_issue_and_project():
    items = [
        _item("status", None, "Paused", kind="project", project="A"),
        _item("status", None, "Active", kind="project", project="B"),
    ]
    out = fold(items)
    assert "[Project A] Status: Paused" in out
    assert "[Project B] Status: Active" in out


def test_comments_and_status_posts_never_collapse():
    items = [
        _item("comment", None, "one", kind="comment"),
        _item("comment", None, "two", kind="comment"),
        _item("status post", None, "p1", kind="project", project="V"),
        _item("status post", None, "p2", kind="project", project="V"),
    ]
    lines = fold(items).splitlines()[1:]
    assert len(lines) == 4


def test_labels_concatenate_and_cancel():
    items = [
        _item("labels", None, "+Feature, -Bug"),
        _item("labels", None, "+Urgent"),
        _item("labels", None, "-Feature", actor="Z"),
    ]
    assert fold(items) == "Since your last turn:\n- Labels: -Bug, +Urgent (Z)"


def test_labels_fully_cancelled_dropped():
    items = [_item("labels", None, "+Feature"), _item("labels", None, "-Feature")]
    assert fold(items) is None


def test_cap_summarises_oldest_first():
    items = [_item("priority", "Low", "High"), _item("description", None, "d" * 300)]
    items += [_item("comment", None, f"comment number {i:03d} " + "y" * 60, kind="comment",
                    actor="Bob") for i in range(100)]
    cap = 1000
    out = fold(items, cap=cap)
    assert len(out) <= cap
    lines = out.splitlines()
    assert lines[0] == "Since your last turn:"
    summary = lines[-1]
    assert summary.startswith("- +") and " earlier changes (" in summary
    n = int(summary[3:].split(" ", 1)[0])
    kept = lines[1:-1]
    assert n + len(kept) == 102
    assert summary.endswith("(priority, description, comment)")
    # newest items intact and in chronological order
    assert kept[-1] == '- Comment: "comment number 099 ' + "y" * 60 + '" (Bob)'
    assert kept[-2].startswith('- Comment: "comment number 098 ')


def test_cap_default_is_constant():
    items = [_item("comment", None, f"c{i} " + "z" * 150, kind="comment") for i in range(100)]
    assert len(fold(items)) <= DIGEST_CAP_CHARS


def test_single_line_over_cap_truncated():
    items = [_item("link", None, "u" * 500, kind="attachment")]
    out = fold(items, cap=120)
    assert len(out) <= 120
    assert out.startswith("Since your last turn:\n- Link: uuu")
    assert out.endswith("…")


# ------------------------------------------------- document items (RET-341)


def _doc(field, old=None, new=None, *, document="Spec: X", ref=None, actor="Mike",
         issue_id="ISS-1"):
    return ContextItem(issue_id=issue_id, kind="document", field=field, old=old, new=new,
                       actor=actor, at="2026-12-16T10:00:00Z", document=document, ref=ref)


def _line(item):
    return fold([item]).splitlines()[1]


def test_document_comment_with_quote():
    item = _doc("comment", "the para", "why?", ref="c1 on abc123")
    assert _line(item) == (
        '- [Document "Spec: X"] Comment on "the para": "why?" (Mike; reply_to c1 on abc123)')


def test_document_comment_without_quote():
    item = _doc("comment", None, "why?", ref="c1 on abc123")
    assert _line(item) == '- [Document "Spec: X"] Comment: "why?" (Mike; reply_to c1 on abc123)'


def test_document_reply():
    item = _doc("reply", None, "agreed", ref="c2 on abc123")
    assert _line(item) == '- [Document "Spec: X"] Reply: "agreed" (Mike; reply_to c2 on abc123)'


def test_document_mention():
    item = _doc("mention", "the para", "@hermes look", ref="c3 on abc123")
    assert _line(item) == (
        '- [Document "Spec: X"] @mention on "the para": "@hermes look" '
        "(Mike; reply_to c3 on abc123)")


def test_document_mention_without_quote():
    item = _doc("mention", None, "@hermes look", ref="c3 on abc123")
    assert _line(item) == (
        '- [Document "Spec: X"] @mention: "@hermes look" (Mike; reply_to c3 on abc123)')


def test_document_edited():
    assert _line(_doc("edited")) == '- [Document "Spec: X"] Edited (Mike)'


def test_document_title():
    assert _line(_doc("title", "A", "B", document="B")) == '- [Document "B"] Title: A → B (Mike)'


def test_document_new():
    assert _line(_doc("new", None, "Spec: X")) == '- [Document "Spec: X"] New document (Mike)'


def test_document_deleted():
    assert _line(_doc("deleted")) == '- [Document "Spec: X"] Deleted (Mike)'


def test_document_title_and_quotes_flattened_and_capped():
    item = _doc("comment", "a\nb", "x" * 500, document="Two\nlines", ref="c1 on s")
    line = _line(item)
    assert line.startswith('- [Document "Two lines"] Comment on "a b": "' + "x" * 199 + '…"')


def test_document_edits_collapse_per_document():
    items = [
        _doc("edited", actor="Ann"),
        _doc("edited", document="Other", actor="Bob"),
        _doc("edited", actor="Cy"),
        _doc("edited", actor="Mike"),
    ]
    assert fold(items) == (
        "Since your last turn:\n"
        '- [Document "Other"] Edited (Bob)\n'
        '- [Document "Spec: X"] Edited (Mike)'
    )


def test_document_title_changes_collapse_earliest_old_latest_new():
    items = [_doc("title", "A", "B", document="B"), _doc("title", "B", "C", document="B")]
    assert fold(items).splitlines()[1:] == ['- [Document "B"] Title: A → C (Mike)']


def test_document_comments_never_collapse():
    items = [
        _doc("comment", None, "one", ref="c1 on s"),
        _doc("comment", None, "two", ref="c2 on s"),
        _doc("reply", None, "three", ref="c3 on s"),
        _doc("reply", None, "four", ref="c4 on s"),
        _doc("mention", None, "five", ref="c5 on s"),
        _doc("mention", None, "six", ref="c6 on s"),
    ]
    assert len(fold(items).splitlines()) == 7
