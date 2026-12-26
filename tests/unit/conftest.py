"""Unit-test defaults for external turn provenance checks."""
from __future__ import annotations

import pytest

from app.services import patrol_guard


@pytest.fixture(autouse=True)
def _disable_patrol_source_for_unrelated_unit_tests(request, monkeypatch):
    """Keep ordinary unit tests independent of ambient patrol turn state.

    Tests that exercise patrol_guard directly opt out with ``patrol_real``.
    """
    if request.node.get_closest_marker("patrol_real"):
        return

    async def no_patrol_turn(*_args, **_kwargs):
        return None

    monkeypatch.setattr(patrol_guard, "_load_turn", no_patrol_turn)
