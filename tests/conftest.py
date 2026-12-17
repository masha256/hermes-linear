"""Shared test helpers."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "probe"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture(autouse=True)
def _fresh_payload_log():
    """Every test starts as a fresh process for the router's first-payload logging."""
    from hermes_linear import router

    router._PAYLOADS_LOGGED.clear()
    yield


def fixture_names() -> list[str]:
    """Names of all scrubbed probe fixtures (file stem == fixture name)."""
    return sorted(p.stem for p in FIXTURE_DIR.glob("*.json"))


def load_fixture(name: str) -> dict:
    """Return the scrubbed webhook ``payload`` of the probe event ``name``."""
    with open(FIXTURE_DIR / f"{name}.json", encoding="utf-8") as fh:
        return json.load(fh)
