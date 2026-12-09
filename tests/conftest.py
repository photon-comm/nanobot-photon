from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from nanobot.config.loader import set_config_path

OWNER = "+15551234567"


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    previous = set_config_path(tmp_path / "config.json")
    monkeypatch.setenv("PHOTON_PROJECT_ID", "pho_prj_test")
    monkeypatch.setenv("PHOTON_API_KEY", "test-key")
    monkeypatch.setenv("PHOTON_ALLOWED_USERS", OWNER)
    yield tmp_path
    set_config_path(previous)
