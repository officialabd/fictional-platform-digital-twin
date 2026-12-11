"""Advisor in the service: runs in the background, asks again only when confidence rises,
stores advice and logs decisions."""

import threading
import time

import pytest

from twin.advisor.worker import AdvisorWorker
from twin.impact import Mode
from twin.model import load_graph
from twin.monitoring import Event
from twin.service import Recorder
from twin.store import TwinStore, record_decision


@pytest.fixture(scope="module")
def G():
    return load_graph()


@pytest.fixture
def store(tmp_path):
    s = TwinStore(tmp_path / "twin.db")
    yield s
    s.close()


class Gate:
    """A fake LLM that waits until the test lets it answer."""

    model = "fake"

    def __init__(self):
        self.go = threading.Event()
        self.calls = 0

    def chat(self, system, user, schema):
        self.calls += 1
        self.go.wait(5)
        return '{"summary": "If this holds, PT201 is wrong.", "caveats": [], ' \
               '"actions": [{"id": "S-PT201-2", "reason": "Check PT401."}]}'


def wait_for(recorder, store, n, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        recorder.save_advice()
        if len(store.advice(current_only=False)) >= n:
            return
        time.sleep(0.02)
    raise AssertionError("advice did not arrive")


def hyp(kind, confidence):
    return Event(kind, "PT201", 151.0, mode=Mode.WRONG_READINGS,
                 evidence="PV201 pv_closed_no_rise", confidence=confidence)


def test_slow_llm_does_not_hold_up_the_service(G, store):
    gate = Gate()
    recorder = Recorder(G, store, AdvisorWorker(gate, G))
    start = time.monotonic()
    recorder.apply([hyp("hyp_open", "medium")], wall=1.0)
    recorder.save_advice()
    assert time.monotonic() - start < 1.0 and store.advice() == []
    gate.go.set()
    wait_for(recorder, store, 1)
    advice = store.advice()[0]
    assert advice["source"] == "llm"
    assert [a["id"] for a in advice["actions"]] == ["S-PT201-1", "S-PT201-2"]  # lead added


def test_asks_again_only_when_confidence_rises(G, store):
    gate = Gate()
    gate.go.set()
    recorder = Recorder(G, store, AdvisorWorker(gate, G))
    recorder.apply([hyp("hyp_open", "medium")], wall=1.0)
    wait_for(recorder, store, 1)
    recorder.apply([hyp("hyp_update", "medium")], wall=2.0)  # new evidence, same confidence
    recorder.apply([hyp("hyp_update", "high")], wall=3.0)
    wait_for(recorder, store, 2)
    assert gate.calls == 2
    current = store.advice()
    assert len(current) == 1 and current[0]["confidence"] == "high"  # old one superseded


def test_only_the_newest_waiting_request_is_answered(G, store):
    gate = Gate()
    recorder = Recorder(G, store, AdvisorWorker(gate, G))
    recorder.apply([hyp("hyp_open", "low")], wall=1.0)
    deadline = time.monotonic() + 5
    while gate.calls == 0 and time.monotonic() < deadline:  # the worker is busy with "low"
        time.sleep(0.01)
    recorder.apply([hyp("hyp_update", "medium")], wall=2.0)
    recorder.apply([hyp("hyp_update", "high")], wall=3.0)
    gate.go.set()
    wait_for(recorder, store, 2)
    time.sleep(0.2)
    recorder.save_advice()
    assert gate.calls == 2  # low and high; medium was skipped


def test_no_llm_still_gives_catalog_advice(G, store):
    recorder = Recorder(G, store, AdvisorWorker(None, G))
    recorder.apply([hyp("hyp_open", "medium")], wall=1.0)
    wait_for(recorder, store, 1)
    assert store.advice()[0]["source"] == "fallback"


def test_decision_is_logged_from_another_connection(G, store, tmp_path):
    recorder = Recorder(G, store, AdvisorWorker(None, G))
    recorder.apply([hyp("hyp_open", "medium")], wall=1.0)
    wait_for(recorder, store, 1)
    store.commit()
    advice_id = store.advice()[0]["id"]
    record_decision(tmp_path / "twin.db", advice_id, "S-PT201-1", "approved", "on it", 5.0)
    assert store.decisions()[0]["decision"] == "approved"
    with pytest.raises(ValueError):
        record_decision(tmp_path / "twin.db", advice_id, "S-PT201-1", "executed", "", 6.0)


def test_runs_from_before_the_advisor_read_as_empty(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "old.db")
    db.execute("CREATE TABLE readings (tag TEXT, ts REAL, value REAL, received_at REAL)")
    db.close()
    old = TwinStore(tmp_path / "old.db", read_only=True)
    assert old.advice() == [] and old.decisions() == []
    old.close()


def test_dashboard_snapshot_shows_advice_and_latest_decision(G, store, tmp_path):
    from twin.dashboard.status import snapshot

    recorder = Recorder(G, store, AdvisorWorker(None, G))
    recorder.apply([hyp("hyp_open", "medium")], wall=1.0)
    wait_for(recorder, store, 1)
    store.commit()
    path = tmp_path / "twin.db"
    advice_id = store.advice()[0]["id"]
    record_decision(path, advice_id, "S-PT201-1", "approved", "", 5.0)
    record_decision(path, advice_id, "S-PT201-1", "rejected", "changed my mind", 6.0)
    snap = snapshot(path, G, now=10.0)
    hyp_id = snap.hypotheses[0]["id"]
    assert snap.advice_for(hyp_id)["id"] == advice_id
    assert snap.decided(advice_id)["S-PT201-1"]["decision"] == "rejected"


def test_dashboard_keeps_the_advice_being_read_until_the_operator_switches(G, store, tmp_path):
    from twin.dashboard.status import snapshot

    gate = Gate()
    gate.go.set()
    recorder = Recorder(G, store, AdvisorWorker(gate, G))
    recorder.apply([hyp("hyp_open", "medium")], wall=1.0)
    wait_for(recorder, store, 1)
    store.commit()
    path = tmp_path / "twin.db"
    hyp_id = snapshot(path, G, now=10.0).hypotheses[0]["id"]
    first, newer = snapshot(path, G, now=10.0).shown_advice(hyp_id, None)
    assert not newer
    recorder.apply([hyp("hyp_update", "high")], wall=3.0)
    wait_for(recorder, store, 2)
    store.commit()
    snap = snapshot(path, G, now=20.0)
    shown, newer = snap.shown_advice(hyp_id, first["id"])
    assert shown["id"] == first["id"] and newer  # old list stays, notice shown
    latest = snap.advice_for(hyp_id)
    assert latest["confidence"] == "high"
    assert snap.shown_advice(hyp_id, latest["id"]) == (latest, False)
