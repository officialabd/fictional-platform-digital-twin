"""Advisor LLM step, with a fake client: good answers pass, anything else falls back."""

import json

import pytest

from twin.advisor import context
from twin.advisor.catalog import Catalog, lead_action
from twin.advisor.llm import advise
from twin.impact import Mode, analyze
from twin.model import load_graph


class Fake:
    model = "fake"

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def chat(self, system, user, schema):
        self.calls.append(user)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer if isinstance(self.answer, str) else json.dumps(self.answer)


@pytest.fixture(scope="module")
def G():
    return load_graph()


@pytest.fixture(scope="module")
def case(G):
    actions = Catalog(G).candidates("PT201", Mode.WRONG_READINGS)
    hyp = {"node": "PT201", "mode": Mode.WRONG_READINGS, "confidence": "high",
           "evidence": "PV201 pv_closed_no_rise"}
    ctx = context.build(G, hyp, analyze(G, "PT201", Mode.WRONG_READINGS).to_dict(), [], {},
                        now=0.0, actions=actions)
    return ctx, actions


def good(**changes):
    answer = {"summary": "If this hypothesis holds (high confidence), PT201 is lying.",
              "actions": [{"id": "S-PT201-2", "reason": "PT401 disagrees with PT201."},
                          {"id": "S-PT201-1", "reason": "Neither loop nor trip will act."}],
              "caveats": ["Check PT401 is fresh."]}
    return answer | changes


def run(G, case, answer):
    ctx, actions = case
    return advise(Fake(answer), ctx, actions, G)


def test_good_answer_keeps_the_llm_order(G, case):
    picks = [{"id": "S-PT201-1", "reason": "Neither loop nor trip will act."},
             {"id": "S-PT201-4", "reason": "Shut down if unsure."},
             {"id": "S-PT201-2", "reason": "PT401 disagrees with PT201."}]
    advice = run(G, case, good(actions=picks))
    assert advice.source == "llm" and not advice.error
    assert [a["id"] for a in advice.actions] == ["S-PT201-1", "S-PT201-4", "S-PT201-2"]
    assert advice.actions[2]["text"].startswith("Get the true separator pressure")


def test_lead_action_is_marked_in_the_prompt(G, case):
    ctx, _ = case
    marked = [a["id"] for a in ctx["candidate_actions"] if a.get("first")]
    assert marked == ["S-PT201-1"]


def test_lead_action_is_moved_first_and_keeps_the_llm_reason(G, case):
    advice = run(G, case, good())  # S-PT201-2, then S-PT201-1
    assert [a["id"] for a in advice.actions] == ["S-PT201-1", "S-PT201-2"]
    assert advice.actions[0]["reason"] == "Neither loop nor trip will act."
    assert advice.error == "moved S-PT201-1 first"


def test_lead_action_is_added_with_the_catalog_reason_when_left_out(G, case):
    _, actions = case
    advice = run(G, case, good(actions=[{"id": "S-PT201-2", "reason": "Check PT401."}]))
    assert [a["id"] for a in advice.actions] == ["S-PT201-1", "S-PT201-2"]
    assert advice.actions[0]["reason"] == actions[0].why
    assert advice.error == "added S-PT201-1 first"


def test_no_lead_when_only_generic_actions_match(G):
    actions = Catalog(G).candidates("TT201", Mode.WRONG_READINGS)  # no specific rows
    assert actions and not any(a.specific for a in actions)
    assert lead_action(actions) is None


def test_unknown_action_id_is_dropped_and_the_rest_kept(G, case):
    picks = [{"id": "G-ACT-4", "reason": "Close XV999."},  # invented, and its reason too
             {"id": "S-PT201-2", "reason": "Check PT401."}]
    advice = run(G, case, good(actions=picks))
    assert advice.source == "llm"
    assert [a["id"] for a in advice.actions] == ["S-PT201-1", "S-PT201-2"]
    assert advice.error == "dropped unknown action ids: G-ACT-4; added S-PT201-1 first"


def test_only_unknown_action_ids_fall_back(G, case):
    advice = run(G, case, good(actions=[{"id": "S-MADE-UP", "reason": "x"}]))
    assert advice.source == "fallback" and "no known action ids" in advice.error
    assert advice.actions[0]["id"] == "S-PT201-1"  # catalog priority order


def test_invented_tag_falls_back(G, case):
    advice = run(G, case, good(caveats=["Also close XV999."]))
    assert advice.source == "fallback" and "XV999" in advice.error


def test_bad_json_falls_back(G, case):
    assert run(G, case, "Sure! Here is my advice:").source == "fallback"


def test_empty_actions_fall_back(G, case):
    assert run(G, case, good(actions=[])).source == "fallback"


def test_client_error_falls_back(G, case):
    advice = run(G, case, TimeoutError("timed out"))
    assert advice.source == "fallback" and "TimeoutError" in advice.error


def test_no_client_gives_fallback_without_calling(G, case):
    ctx, actions = case
    advice = advise(None, ctx, actions, G)
    assert advice.source == "fallback" and advice.error == "advisor disabled"


def test_a_single_caveat_as_text_is_accepted(G, case):
    advice = run(G, case, good(caveats="Check PT401 is fresh."))
    assert advice.source == "llm" and advice.caveats == ["Check PT401 is fresh."]


def test_repeated_action_is_kept_once(G, case):
    twice = [{"id": "S-PT201-1", "reason": "a"}, {"id": "S-PT201-1", "reason": "b"}]
    assert [a["id"] for a in run(G, case, good(actions=twice)).actions] == ["S-PT201-1"]


def test_prompt_and_raw_answer_are_kept_for_week_10(G, case):
    advice = run(G, case, good())
    assert '"S-PT201-1"' in advice.prompt and advice.raw.startswith("{")
