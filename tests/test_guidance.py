"""Tests for hermes_linear.guidance (RET-311 spec §3.2 normalised rules)."""

from __future__ import annotations

from hermes_linear import guidance

TEAM = {"id": "t-1", "key": "RET", "name": "Retail", "displayName": "Retail team",
        "parentId": "t-0"}


def test_normalise_team_and_workspace():
    raw = [
        {"body": "Team rule", "origin": {"type": "Team", "team": TEAM}},
        {"body": "Org rule", "origin": {"type": "Organization"}},
        {"body": "No display name",
         "origin": {"type": "Team", "team": {**TEAM, "displayName": None, "parentId": None}}},
    ]
    assert guidance.normalise(raw) == [
        {"body": "Team rule", "origin": "team", "team": "Retail team", "team_id": "t-1",
         "parent_id": "t-0"},
        {"body": "Org rule", "origin": "workspace", "team": None, "team_id": None,
         "parent_id": None},
        {"body": "No display name", "origin": "team", "team": "Retail", "team_id": "t-1",
         "parent_id": None},
    ]


def test_normalise_drops_empty():
    raw = [
        {"body": "", "origin": {"type": "Organization"}},
        {"body": "   \n", "origin": {"type": "Organization"}},
        {"body": None, "origin": {"type": "Organization"}},
        {"origin": {"type": "Organization"}},
        "not a rule",
        {"body": "kept", "origin": {"type": "Organization"}},
    ]
    assert [r["body"] for r in guidance.normalise(raw)] == ["kept"]
    assert guidance.normalise(None) == []
    assert guidance.normalise({"body": "x"}) == []
    assert guidance.normalise("x") == []
    assert guidance.normalise([]) == []


# ------------------------------------------------------------------ render (spec §3.3)


def _team(body, name, team_id, parent_id=None):
    return {"body": body, "origin": "team", "team": name, "team_id": team_id,
            "parent_id": parent_id}


def _ws(body):
    return {"body": body, "origin": "workspace", "team": None, "team_id": None,
            "parent_id": None}


def test_block_exact_copy():
    rules = [_ws("Use UK spelling"), _team("Be terse", "Retail", "t-1")]
    assert guidance.render(rules) == (
        "<linear-guidance>\n"
        "Guidance configured in Linear for this agent. Team guidance outranks workspace "
        "guidance.\n"
        "\n"
        "## Team: Retail\n"
        "Be terse\n"
        "\n"
        "## Workspace\n"
        "Use UK spelling\n"
        "</linear-guidance>"
    )


def test_team_nearest_first():
    a = _team("Parent rule", "A", "t-a")
    b = _team("Child rule", "B", "t-b", parent_id="t-a")
    c = _team("Other rule", "C", "t-c", parent_id="t-unlisted")
    out = guidance.render([a, _ws("Org rule"), c, b])
    order = [out.index(s) for s in ("## Team: B", "## Team: A", "## Team: C", "## Workspace")]
    # B (child of A) before A; C keeps Linear's order after A; workspace last
    assert order == sorted(order)


def test_team_nearest_first_three_levels():
    root = _team("r", "Root", "t-0")
    mid = _team("m", "Mid", "t-1", parent_id="t-0")
    leaf = _team("l", "Leaf", "t-2", parent_id="t-1")
    out = guidance.render([root, mid, leaf])
    assert out.index("## Team: Leaf") < out.index("## Team: Mid") < out.index("## Team: Root")


def test_team_child_moves_only_before_its_parent():
    x = _team("x", "X", "t-x")
    a = _team("a", "A", "t-a")
    b = _team("b", "B", "t-b", parent_id="t-a")
    out = guidance.render([x, a, b])
    assert out.index("## Team: X") < out.index("## Team: B") < out.index("## Team: A")


def test_team_parent_cycle_terminates():
    a = _team("a", "A", "t-a", parent_id="t-b")
    b = _team("b", "B", "t-b", parent_id="t-a")
    out = guidance.render([a, b])
    assert out.count("## Team: A") == 1 and out.count("## Team: B") == 1


def test_block_skips_empty_rules():
    out = guidance.render([_ws("  "), _team("", "A", "t-a"), _ws("kept"), "junk",
                           {"origin": "workspace"}])
    assert out.count("## ") == 1 and "kept" in out
    assert guidance.render([_ws(" \n "), _team("", "A", "t-a")]) is None


def test_render_none_for_no_rules():
    assert guidance.render([]) is None
    assert guidance.render(None) is None


def test_cap_keeps_whole_rules_then_head_of_next():
    bodies = [f"rule {i} " + "x" * 1_500 for i in range(10)]
    out = guidance.render([_ws(b) for b in bodies])
    marker = "[guidance truncated]"
    assert guidance.GUIDANCE_MAX == 8_000
    assert len(out) <= guidance.GUIDANCE_MAX
    assert out.endswith(f"{marker}\n</linear-guidance>")
    kept = [b for b in bodies if b in out]
    assert 0 < len(kept) < len(bodies)
    assert kept == bodies[:len(kept)]  # whole rules, from the top
    cut = len(kept)
    assert f"rule {cut} " in out  # the next rule's head
    for i in range(cut + 1, len(bodies)):
        assert f"rule {i} " not in out  # nothing after the cut rule
    assert out.count("## Workspace") == cut + 1


def test_cap_single_oversized_rule_keeps_its_head():
    body = "\n".join(f"line {i} " + "y" * 60 for i in range(200))  # ~14 KB
    out = guidance.render([_ws(body)])
    assert len(out) <= guidance.GUIDANCE_MAX
    assert out.endswith("[guidance truncated]\n</linear-guidance>")
    assert "## Workspace\nline 0 " in out
    assert len(out) > guidance.GUIDANCE_MAX - 200  # the budget is used, not dropped


def test_cap_small_team_then_huge_workspace():
    out = guidance.render([_ws("w" * 9_000), _team("t" * 100, "A", "t-a")])
    assert len(out) <= guidance.GUIDANCE_MAX
    assert "## Team: A\n" + "t" * 100 + "\n" in out  # team rule whole
    assert "## Workspace\nwww" in out  # workspace head
    assert out.index("## Team: A") < out.index("## Workspace")
    assert out.endswith("[guidance truncated]\n</linear-guidance>")


def test_cap_not_marked_when_it_fits():
    out = guidance.render([_ws("short")])
    assert "[guidance truncated]" not in out
