"""Shared test isolation."""

from __future__ import annotations

import pytest

from ai_council import credentials


@pytest.fixture(autouse=True)
def _isolated_saved_keys(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep every test away from keys saved on this machine: saved keys resolve to an empty temp folder."""
    home = tmp_path_factory.mktemp("saved-keys-home")
    monkeypatch.setattr(credentials, "get_home", lambda: home)
