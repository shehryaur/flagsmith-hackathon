"""Keep tests from writing into the live dashboard's activity log (run/activity.jsonl)."""

import pytest

from condition import activity


@pytest.fixture(autouse=True)
def _isolated_activity_log(tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "LOG", tmp_path / "activity.jsonl")
