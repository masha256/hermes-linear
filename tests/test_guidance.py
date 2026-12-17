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
