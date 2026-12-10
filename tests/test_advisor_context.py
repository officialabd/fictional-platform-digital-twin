"""Advisor context: only what the twin has, kept to the tags that matter."""

import pytest

from twin.advisor import context
from twin.advisor.catalog import Catalog
from twin.impact import Mode, analyze
from twin.model import load_graph
from twin.store import Latest


@pytest.fixture(scope="module")
def G():
    return load_graph()


@pytest.fixture
def pt201(G):
    hyp = {"node": "PT201", "mode": Mode.WRONG_READINGS, "confidence": "high",
           "evidence": "PV201 pv_closed_no_rise, FT701 flare_high_pressure_normal"}
    impact = analyze(G, "PT201", Mode.WRONG_READINGS).to_dict()
    flags = [{"node": "FT701", "check_name": "flare_high_pressure_normal", "severity": "alarm",
              "detail": "flare high while PT201 normal"}]
    latest = {"PT201": Latest("PT201", 300.0, 19.0, received_at=1000.0),
              "PT401": Latest("PT401", 300.0, 23.5, received_at=990.0)}
    actions = Catalog(G).candidates("PT201", Mode.WRONG_READINGS)
    return context.build(G, hyp, impact, flags, latest, now=1002.0, actions=actions)


def test_hypothesis_and_candidates_are_included(pt201):
    assert pt201["hypothesis"]["node"] == "PT201"
    assert pt201["hypothesis"]["confidence"] == "high"
    assert pt201["candidate_actions"][0]["id"] == "S-PT201-1"


def test_readings_carry_age_and_stale_mark(pt201):
    rows = {r["tag"]: r for r in pt201["readings"]}
    assert rows["PT201"]["age_s"] == 2.0 and not rows["PT201"]["stale"]
    assert rows["PT401"]["stale"]  # 12 s old
    assert rows["PT201"]["normal"] == "18 to 22"


def test_tags_named_in_actions_and_evidence_are_shown(pt201):
    tags = {r["tag"] for r in pt201["readings"]}
    assert {"PT201", "PT401", "FT201", "PV201", "FT701"} <= tags


def test_a_tag_never_received_has_no_value(pt201):
    rows = {r["tag"]: r for r in pt201["readings"]}
    assert rows["FT201"]["value"] is None and "age_s" not in rows["FT201"]


def test_damage_carries_rule_and_path(pt201):
    assert pt201["damage"]
    assert all(d["path"].startswith("PT201") for d in pt201["damage"])
