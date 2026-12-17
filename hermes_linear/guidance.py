"""Agent guidance configured in Linear (RET-311 spec §3; RET-352).

Linear sends the workspace's and teams' guidance on agent-session webhooks as
``guidance: [{body, origin}]`` where ``origin`` is ``{type: "Organization"}`` or
``{type: "Team", team: {id, key, name, displayName, parentId}}``. ``normalise`` turns that
into the rules the store keeps per agent session (§3.1, §3.2):

``{"body": str, "origin": "team" | "workspace", "team": str | None, "team_id": str | None,
"parent_id": str | None}``

Rules with an empty body are dropped; anything that is not a list normalises to ``[]``.
``render`` turns stored rules into the ``<linear-guidance>`` block the ``pre_llm_call`` hook
injects into every turn (§3.3). This module imports nothing from Hermes.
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


# ------------------------------------------------------------------ render (spec §3.3)

GUIDANCE_MAX = 8_000
_OPEN = "<linear-guidance>"
_CLOSE = "</linear-guidance>"
_INTRO = ("Guidance configured in Linear for this agent. Team guidance outranks workspace "
          "guidance.")
_TRUNCATED = "[guidance truncated]"
#: A cut rule backs off to a word/line boundary only this far; past it, a hard cut.
_CUT_BACKOFF = 200


def _body(rule: Any) -> str | None:
    if not isinstance(rule, dict) or not isinstance(rule.get("body"), str):
        return None
    return rule["body"].strip() or None


def _nearest_first(teams: list[dict]) -> list[dict]:
    """Team rules with each team placed before its listed parent; otherwise Linear's order.

    Walking Linear's order, a rule is emitted only after the rules of its listed child teams
    (recursively), so a child moves just ahead of its parent and nothing else moves. A
    ``parentId`` cycle is cut where it closes."""
    out: list[int] = []
    done: set[int] = set()

    def emit(i: int, path: frozenset) -> None:
        if i in done or i in path:
            return
        tid = teams[i].get("team_id")
        if tid:
            for j, t in enumerate(teams):
                if j != i and t.get("parent_id") == tid:
                    emit(j, path | {i})
        if i not in done:
            done.add(i)
            out.append(i)

    for i in range(len(teams)):
        emit(i, frozenset())
    return [teams[i] for i in out]


def _section(rule: dict, body: str) -> str:
    if rule.get("origin") == "team":
        name = rule.get("team")
        return f"## Team: {name}\n{body}" if name else f"## Team\n{body}"
    return f"## Workspace\n{body}"


def render(rules: Any) -> str | None:
    """The ``<linear-guidance>`` block for the stored rules (spec §3.3), or None for none.

    Team rules first, nearest team first, then workspace rules; rules with an empty body are
    skipped. Capped at ``GUIDANCE_MAX`` chars, marker included: whole rules are kept from the
    top, the first rule that does not fit is cut to the remaining room (at a nearby word or
    line boundary, else hard), later rules are dropped, and a cut block
    ends with ``[guidance truncated]`` before the closing tag."""
    kept = [r for r in rules or [] if _body(r) is not None]
    if not kept:
        return None
    teams = _nearest_first([r for r in kept if r.get("origin") == "team"])
    rest = [r for r in kept if r.get("origin") != "team"]
    pieces = [f"\n{_section(r, _body(r) or '')}\n" for r in teams + rest]
    head = f"{_OPEN}\n{_INTRO}\n"
    block = head + "".join(pieces) + _CLOSE
    if len(block) <= GUIDANCE_MAX:
        return block
    cut_tail = f"\n{_TRUNCATED}\n{_CLOSE}"
    out = head
    for piece in pieces:
        if len(out) + len(piece) + len(cut_tail) <= GUIDANCE_MAX:
            out += piece
            continue
        out += _cut(piece, GUIDANCE_MAX - len(out) - len(cut_tail))
        break
    return out + cut_tail


def _cut(piece: str, room: int) -> str:
    """The head of ``piece`` (``"\\n## <section>\\n<body>\\n"``) in ``room`` chars, ending in a
    newline: cut at the last whitespace within ``_CUT_BACKOFF`` chars of the end (and past
    the section line), else hard. ``""`` when not even the section line and one char of
    body fit."""
    title_end = piece.index("\n", 1) + 1  # past the "## …" line
    if room - 1 <= title_end:
        return ""
    head = piece[:room - 1]
    stop = max(head.rfind("\n"), head.rfind(" "))
    if stop > max(title_end, len(head) - _CUT_BACKOFF):
        head = head[:stop]
    return head.rstrip() + "\n"


__all__ = ["GUIDANCE_MAX", "normalise", "render"]
