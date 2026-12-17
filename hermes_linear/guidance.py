"""Agent guidance configured in Linear (RET-311 spec §3; RET-352).

Linear sends the workspace's and teams' guidance on agent-session webhooks as
``guidance: [{body, origin}]`` where ``origin`` is ``{type: "Organization"}`` or
``{type: "Team", team: {id, key, name, displayName, parentId}}``. ``normalise`` turns that
into the rules the store keeps per agent session (§3.1, §3.2):

``{"body": str, "origin": "team" | "workspace", "team": str | None, "team_id": str | None,
"parent_id": str | None}``

Rules with an empty body are dropped; anything that is not a list normalises to ``[]``.
This module imports nothing from Hermes.
"""

from __future__ import annotations

from typing import Any


def _str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _d(obj: Any) -> dict:
    return obj if isinstance(obj, dict) else {}


def _rule(raw: Any) -> dict | None:
    if not isinstance(raw, dict):
        return None
    body = raw.get("body")
    if not isinstance(body, str) or not body.strip():
        return None
    origin = _d(raw.get("origin"))
    if origin.get("type") == "Team":
        team = _d(origin.get("team"))
        return {"body": body.strip(), "origin": "team",
                "team": _str(team.get("displayName")) or _str(team.get("name")),
                "team_id": _str(team.get("id")), "parent_id": _str(team.get("parentId"))}
    return {"body": body.strip(), "origin": "workspace", "team": None, "team_id": None,
            "parent_id": None}


def normalise(raw: Any) -> list[dict]:
    """The webhook's ``guidance`` value as normalised rules, in Linear's order."""
    if not isinstance(raw, list):
        return []
    return [r for r in map(_rule, raw) if r is not None]


__all__ = ["normalise"]
