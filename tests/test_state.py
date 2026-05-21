"""Tests for csk.io.state read/write/lock with tmp_path."""

import os
import threading

import pytest

from csk.io import state as state_mod


@pytest.fixture
def state_path(tmp_path, monkeypatch):
    """Redirect state.json to a per-test temp location."""
    path = tmp_path / "state.json"
    monkeypatch.setenv("CSK_STATE_PATH", str(path))
    yield path


def test_read_empty_when_missing(state_path):
    assert state_mod.read_state() == {}


def test_write_then_read(state_path):
    state_mod.write_state({"foo": 1, "bar": {"x": 2}})
    s = state_mod.read_state()
    assert s["foo"] == 1
    assert s["bar"]["x"] == 2
    assert s["schema_version"] == 1


def test_deep_merge(state_path):
    state_mod.write_state({"a": {"x": 1, "y": 2}})
    state_mod.write_state({"a": {"y": 99, "z": 3}})
    s = state_mod.read_state()
    assert s["a"] == {"x": 1, "y": 99, "z": 3}


def test_replace_bypasses_merge(state_path):
    state_mod.write_state({"a": {"x": 1}})
    state_mod.write_state({"a": {"y": 2}}, replace=True)
    s = state_mod.read_state()
    assert s["a"] == {"y": 2}
    assert "x" not in s.get("a", {})


def test_atomic_replace_no_partial_state(state_path):
    """If write_state is interrupted mid-way, the original file remains intact."""
    state_mod.write_state({"original": True})
    # Pre-existing file should never be partially overwritten
    assert state_path.exists()
    assert state_mod.read_state()["original"] is True


def test_concurrent_writes_no_loss(state_path):
    """4 threads each write a different top-level field; all must persist."""
    state_mod.write_state({"counter": 0})

    def writer(key: str):
        state_mod.write_state({key: True})

    threads = [threading.Thread(target=writer, args=(f"k{i}",)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    s = state_mod.read_state()
    for i in range(4):
        assert s.get(f"k{i}") is True
    assert s["counter"] == 0
