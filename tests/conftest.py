"""Shared by every test: never use the real mode, limits or usage record."""
import shutil

import pytest

from buddy import safety


@pytest.fixture(autouse=True)
def separate_safety_files(monkeypatch, tmp_path):
    settings = tmp_path / "safety.yaml"
    shutil.copy(safety.SETTINGS_PATH, settings)
    monkeypatch.setattr(safety, "SETTINGS_PATH", settings)
    monkeypatch.setattr(safety, "LEDGER_PATH", tmp_path / "usage.db")
    safety.set_mode("observe")
