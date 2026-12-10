"""Validation scoring on small hand-made runs."""

import json
import sqlite3
from pathlib import Path

import pytest

from validation.validate import (
    Expected,
    ExpectedImpact,
    Range,
    load_expected,
    load_expected_impact,
    read_run,
    scenario_of,
    score,
)

RANGES = {
    "PT201": Range("Separator", 18, 22),
    "FT701": Range("Flare", 50, 150),
}
SPOOF = Expected("spoof_pt201", "PT201", "wrong_readings", "high",
                 must=["S-PT201-1", "S-PT201-2"], should=["G-SEN-1"], first=["S-PT201-1"])


def make_run(tmp_path: Path, *, hypotheses=(), advice=(), truth=(), readings=(),
             events=((60.0, "fault_on", "spoof PT201"),), name="w10-spoof_pt201") -> Path:
    """hypotheses: (node, mode, confidence, since_ts, impacts). advice: (hyp id, source, ids)."""
    run = tmp_path / name
    run.mkdir()
    t = sqlite3.connect(run / "truth.db")
    t.executescript("CREATE TABLE truth (tag TEXT, ts REAL, value REAL);"
                    "CREATE TABLE events (ts REAL, kind TEXT, detail TEXT);")
    t.executemany("INSERT INTO events VALUES (?, ?, ?)", events)
    t.executemany("INSERT INTO truth VALUES (?, ?, ?)", truth or [("PT201", 899.0, 20.0)])
    t.commit()
    t.close()
    w = sqlite3.connect(run / "twin.db")
    w.executescript("""
        CREATE TABLE readings (tag TEXT, ts REAL, value REAL, received_at REAL);
        CREATE TABLE flags (id INTEGER PRIMARY KEY, since_ts REAL);
        CREATE TABLE hypotheses (id INTEGER PRIMARY KEY, node TEXT, mode TEXT,
                                 confidence TEXT, since_ts REAL, impact TEXT);
        CREATE TABLE advice (id INTEGER PRIMARY KEY, hypothesis_id INTEGER, source TEXT,
                             actions TEXT, summary TEXT, caveats TEXT, error TEXT);
    """)
    w.executemany("INSERT INTO readings VALUES (?, ?, ?, 0)", readings)
    for node, mode, conf, since, impacts in hypotheses:
        w.execute("INSERT INTO hypotheses (node, mode, confidence, since_ts, impact) "
                  "VALUES (?, ?, ?, ?, ?)",
                  (node, mode, conf, since, json.dumps({"impacts": impacts})))
    for hid, source, ids in advice:
        w.execute("INSERT INTO advice (hypothesis_id, source, actions, summary, caveats, error) "
                  "VALUES (?, ?, ?, 's', '[]', '')",
                  (hid, source, json.dumps([{"id": i} for i in ids])))
    w.commit()
    w.close()
    return run


def impact(node, effect):
    return {"node": node, "effect": effect}


def test_detected_with_delay_and_confidence(tmp_path):
    run = make_run(tmp_path, hypotheses=[("PT201", "wrong_readings", "high", 151.0, [])])
    s = score(read_run(run, "spoof_pt201", RANGES), SPOOF, [], RANGES)
    assert s.detected and s.confidence_ok and s.delay_s == 91.0
    assert s.detection_pass


def test_low_confidence_fails_detection(tmp_path):
    run = make_run(tmp_path, hypotheses=[("PT201", "wrong_readings", "medium", 151.0, [])])
    s = score(read_run(run, "spoof_pt201", RANGES), SPOOF, [], RANGES)
    assert s.detected and not s.confidence_ok and not s.detection_pass


def test_other_hypothesis_is_a_false_alarm_but_not_at_the_last_tick(tmp_path):
    run = make_run(tmp_path, hypotheses=[
        ("PT201", "wrong_readings", "high", 151.0, []),
        ("LV201", "lost_control", "medium", 300.0, []),
        ("Satellite_Link", "down", "medium", 899.0, []),  # data stopped because the run ended
    ])
    s = score(read_run(run, "spoof_pt201", RANGES), SPOOF, [], RANGES)
    assert s.false_alarms == ["LV201 lost_control @300"]


def test_normal_run_passes_only_with_no_hypotheses(tmp_path):
    normal = Expected("normal", "", "", "", [], [], [])
    quiet = make_run(tmp_path, events=(), name="a-normal")
    noisy = make_run(tmp_path, events=(), name="b-normal",
                     hypotheses=[("PT201", "wrong_readings", "low", 100.0, [])])
    assert score(read_run(quiet, "normal", RANGES), normal, [], RANGES).detection_pass
    assert not score(read_run(noisy, "normal", RANGES), normal, [], RANGES).detection_pass


def test_impact_missing_unwanted_and_any_damage(tmp_path):
    run = make_run(tmp_path, hypotheses=[("PT201", "wrong_readings", "high", 151.0, [
        impact("SIS", "loss_of_protection"), impact("PT201", "loss_of_view")])])
    expected = [
        ExpectedImpact("SIS", "loss_of_protection", True),
        ExpectedImpact("Separator", "process_impact", True),
        ExpectedImpact("*", "damage", False),
    ]
    s = score(read_run(run, "spoof_pt201", RANGES), SPOOF, expected, RANGES)
    assert s.impact_missing == ["Separator process_impact"]
    assert s.impact_unwanted == ["* damage"]  # SIS loss_of_protection is damage


def test_truth_out_of_range_needs_ten_seconds_and_maps_to_equipment(tmp_path):
    truth = [("FT701", float(ts), 200.0) for ts in range(100, 110)]  # 10 s out of range
    truth += [("PT201", float(ts), 30.0) for ts in range(100, 105)]  # only 5 s
    truth += [("PT201", 899.0, 20.0)]  # the run lasts past the hypothesis
    run = make_run(tmp_path, truth=truth,
                   hypotheses=[("PT201", "wrong_readings", "high", 151.0, [])])
    r = read_run(run, "spoof_pt201", RANGES)
    assert r.out_of_range == {"FT701": 100.0}
    s = score(r, SPOOF, [], RANGES)
    assert s.truth_equipment == ["Flare"] and s.truth_not_predicted == ["Flare"]


def test_reading_that_lies_is_found_but_noise_is_not(tmp_path):
    truth = [("PT201", 100.0, 25.0), ("FT701", 100.0, 100.0)]
    readings = [("PT201", 100.0, 19.0), ("FT701", 100.0, 106.0)]  # 150% vs 6% of range
    r = read_run(make_run(tmp_path, truth=truth, readings=readings), "spoof_pt201", RANGES)
    assert r.reported_gap == {"PT201": 1.5}


def test_advice_must_should_and_first(tmp_path):
    run = make_run(
        tmp_path,
        hypotheses=[("PT201", "wrong_readings", "high", 151.0, [])],
        advice=[(1, "llm", ["S-PT201-1", "S-PT201-2"]),  # superseded by the next row
                (1, "llm", ["G-SEN-3", "S-PT201-2", "G-SEN-1", "S-PT201-1"])],
    )
    s = score(read_run(run, "spoof_pt201", RANGES), SPOOF, [], RANGES)
    assert s.must_missing == [] and s.should_present == ["G-SEN-1"]
    assert not s.first_ok  # S-PT201-1 is 4th
    assert s.advice_pass


def test_scenario_from_run_name():
    known = {"spoof_pt201", "normal"}
    assert scenario_of(Path("runs/w10-fix1-spoof_pt201"), known) == "spoof_pt201"
    with pytest.raises(ValueError):
        scenario_of(Path("runs/w10-unknown"), known)


def test_expected_files_name_real_actions_nodes_and_effects():
    root = Path(__file__).resolve().parents[1] / "data"
    actions = {line.split(",")[0] for line in (root / "actions.csv").read_text().splitlines()[1:]}
    nodes = {line.split(",")[0] for line in (root / "nodes.csv").read_text().splitlines()[1:]}
    effects = {"loss_of_control", "loss_of_protection", "process_impact", "stopped", "lost",
               "loss_of_view", "damage"}
    for e in load_expected().values():
        assert set(e.must + e.should + e.first) <= actions, e.scenario
        assert set(e.first) <= set(e.must + e.should), e.scenario
        assert not e.node or e.node in nodes
    for scenario, rows in load_expected_impact().items():
        for r in rows:
            assert r.node == "*" or r.node in nodes, (scenario, r)
            assert r.effect in effects, (scenario, r)
