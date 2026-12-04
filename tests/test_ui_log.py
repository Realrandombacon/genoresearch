"""Tests for research.log rotation in agent/ui.py."""

import os

from agent.ui import _rotate_log_if_needed


def test_rotates_when_over_limit(tmp_path):
    log = tmp_path / "research.log"
    log.write_text("x" * 200, encoding="utf-8")
    _rotate_log_if_needed(str(log), max_bytes=100)
    assert not log.exists()
    rotated = [f for f in os.listdir(tmp_path) if f.startswith("research-")]
    assert len(rotated) == 1 and rotated[0].endswith(".log")


def test_keeps_small_log(tmp_path):
    log = tmp_path / "research.log"
    log.write_text("small", encoding="utf-8")
    _rotate_log_if_needed(str(log), max_bytes=100)
    assert log.read_text(encoding="utf-8") == "small"


def test_missing_log_and_disabled_rotation_are_noops(tmp_path):
    _rotate_log_if_needed(str(tmp_path / "nope.log"), max_bytes=10)
    log = tmp_path / "research.log"
    log.write_text("x" * 50, encoding="utf-8")
    _rotate_log_if_needed(str(log), max_bytes=0)
    assert log.exists()
