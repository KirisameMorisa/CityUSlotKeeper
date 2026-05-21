"""Tests for state.update_state contextmanager + BOOK holdings merge semantics.

Verifies P0-F: BOOK writing holdings.A for a new target_date should NOT
wipe out other target_dates' entries (deep_merge replaces lists wholesale,
which was the original bug).
"""

import json
import os
from pathlib import Path

import pytest

from csk.io import state as state_mod


@pytest.fixture
def state_path(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    monkeypatch.setenv("CSK_STATE_PATH", str(path))
    yield path


def test_update_state_yields_mutable_dict(state_path):
    state_mod.write_state({"foo": 1})
    with state_mod.update_state() as s:
        s["bar"] = 2
        s.setdefault("nested", {})["x"] = 99
    s2 = state_mod.read_state()
    assert s2["foo"] == 1
    assert s2["bar"] == 2
    assert s2["nested"]["x"] == 99


def test_update_state_atomic_under_concurrent(state_path):
    """Multiple update_state calls don't lose each other's writes."""
    import threading

    def add_entry(key: str, value: int):
        with state_mod.update_state() as s:
            s.setdefault("counts", {})
            s["counts"][key] = value

    threads = [threading.Thread(target=add_entry, args=(f"k{i}", i)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    s = state_mod.read_state()
    assert len(s.get("counts", {})) == 5
    for i in range(5):
        assert s["counts"][f"k{i}"] == i


def test_holdings_merge_keeps_other_target_dates(state_path):
    """Simulates the BOOK holdings merge pattern: writing today's holdings
    must NOT erase tomorrow's holdings (or yesterday's not-yet-cancelled)."""
    # Existing state has 5-2 and 5-3 holdings for A
    state_mod.write_state({
        "holdings": {
            "A": [
                {"target_date": "2026-05-02", "hour": 14, "occurrence_id": "occ502-14",
                 "resource_id": "r1", "account": "A"},
                {"target_date": "2026-05-02", "hour": 15, "occurrence_id": "occ502-15",
                 "resource_id": "r1", "account": "A"},
                {"target_date": "2026-05-03", "hour": 16, "occurrence_id": "occ503-16",
                 "resource_id": "r1", "account": "A"},
            ],
            "B": [],
        }
    })

    # Now BOOK runs for target=5-4 with new holdings
    new_holdings_5_4 = [
        {"target_date": "2026-05-04", "hour": 14, "occurrence_id": "occ504-14",
         "resource_id": "r1", "account": "A"},
        {"target_date": "2026-05-04", "hour": 15, "occurrence_id": "occ504-15",
         "resource_id": "r1", "account": "A"},
    ]

    # The fix: keep other target_dates, replace only 5-4
    target_5_4 = "2026-05-04"
    with state_mod.update_state() as s:
        h = s.setdefault("holdings", {"A": [], "B": []})
        kept = [x for x in h.get("A", [])
                if x.get("target_date") != target_5_4]
        h["A"] = kept + new_holdings_5_4

    s = state_mod.read_state()
    a_holdings = s["holdings"]["A"]
    target_dates = sorted({h["target_date"] for h in a_holdings})
    assert target_dates == ["2026-05-02", "2026-05-03", "2026-05-04"]
    # 5-2 and 5-3 entries preserved
    assert len([h for h in a_holdings if h["target_date"] == "2026-05-02"]) == 2
    assert len([h for h in a_holdings if h["target_date"] == "2026-05-03"]) == 1
    assert len([h for h in a_holdings if h["target_date"] == "2026-05-04"]) == 2


def test_cancel_removes_occurrence_from_holdings(state_path):
    """Simulates CANCEL updating holdings: cancelled occurrence_id is removed."""
    state_mod.write_state({
        "holdings": {
            "A": [
                {"target_date": "2026-05-02", "hour": 14, "occurrence_id": "occ502-14",
                 "resource_id": "r1", "account": "A"},
                {"target_date": "2026-05-02", "hour": 15, "occurrence_id": "occ502-15",
                 "resource_id": "r1", "account": "A"},
            ],
            "B": [
                {"target_date": "2026-05-02", "hour": 16, "occurrence_id": "occ502-16",
                 "resource_id": "r1", "account": "B"},
            ],
        }
    })

    cancelled_oids = {"occ502-15", "occ502-16"}
    with state_mod.update_state() as s:
        h = s["holdings"]
        for acc in ("A", "B"):
            h[acc] = [x for x in h.get(acc, [])
                      if x.get("occurrence_id") not in cancelled_oids]

    s = state_mod.read_state()
    a_oids = {h["occurrence_id"] for h in s["holdings"]["A"]}
    b_oids = {h["occurrence_id"] for h in s["holdings"]["B"]}
    assert a_oids == {"occ502-14"}  # 15 removed
    assert b_oids == set()           # 16 removed
