"""Score finished runs against data/validation/expected*.csv and the truth log.

    python -m validation.validate runs/w10-*            # print the report
    python -m validation.validate runs/w10-* --out docs/validation_results.md

Per run it checks three things:
1. Detection: was the expected hypothesis raised, how fast after the fault, at what confidence,
   and which other hypotheses opened (false alarms).
2. Impact: the expected hypothesis's impact list against the hand-written list, and against the
   truth log (which equipment really left its normal range).
3. Advice: the latest advice for that hypothesis against must, should and first actions.
False claims in the advice text are not scored here: the report prints the text to read by hand.
"""

import argparse
import csv
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
CONFIDENCE = {"low": 1, "medium": 2, "high": 3}
# Same set as twin.impact.DAMAGE. Copied, not imported: validation does not depend on the twin.
DAMAGE = {"loss_of_control", "loss_of_protection", "process_impact", "stopped", "lost"}
# A true value must stay out of range this long to count. Filters one tick at a range edge.
OUT_OF_RANGE_S = 10
# Sensor noise is 2% of the normal range (one SD). A gap above 25% of the range is over 12 SD:
# the reading lied, it is not noise.
LIE_FRACTION = 0.25


# ---------- expected results ----------

@dataclass(frozen=True)
class Expected:
    scenario: str
    node: str  # empty: no hypothesis expected
    mode: str
    min_confidence: str
    must: list[str]
    should: list[str]
    first: list[str]


@dataclass(frozen=True)
class ExpectedImpact:
    node: str  # "*" with effect "damage": any damage at all
    effect: str
    expected: bool


def _ids(cell: str) -> list[str]:
    return [x.strip() for x in cell.split(";") if x.strip()]


def load_expected(path: Path = DATA / "validation" / "expected.csv") -> dict[str, Expected]:
    with path.open(newline="", encoding="utf-8") as f:
        return {
            r["scenario"]: Expected(r["scenario"], r["node"], r["mode"], r["min_confidence"],
                                    _ids(r["must"]), _ids(r["should"]), _ids(r["first"]))
            for r in csv.DictReader(f)
        }


def load_expected_impact(
    path: Path = DATA / "validation" / "expected_impact.csv",
) -> dict[str, list[ExpectedImpact]]:
    out: dict[str, list[ExpectedImpact]] = defaultdict(list)
    with path.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            row = ExpectedImpact(r["node"], r["effect"], r["expected"] == "yes")
            out[r["scenario"]].append(row)
    return dict(out)


@dataclass(frozen=True)
class Range:
    equipment: str
    low: float
    high: float


def load_ranges(path: Path = DATA / "nodes.csv") -> dict[str, Range]:
    """Normal range and equipment per tag. Tags without a range (on/off switches) are skipped."""
    out = {}
    with path.open(newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r["normal_min"] and r["normal_max"] and r["normal_min"] != r["normal_max"]:
                out[r["id"]] = Range(r["equipment"] or r["id"], float(r["normal_min"]),
                                     float(r["normal_max"]))
    return out


# ---------- one run ----------

@dataclass
class Hypothesis:
    id: int
    node: str
    mode: str
    confidence: str
    since_ts: float
    impact: list[dict]


@dataclass
class Advice:
    source: str
    actions: list[str]
    summary: str
    caveats: list[str]
    error: str


@dataclass
class Run:
    name: str
    scenario: str
    fault_ts: float | None
    end_ts: float
    hypotheses: list[Hypothesis]
    flag_count: int
    first_flag_ts: float | None
    advice: dict[int, Advice]  # latest advice per hypothesis id
    out_of_range: dict[str, float]  # tag -> first ts its true value left range (after fault)
    reported_gap: dict[str, float]  # tag -> largest |reported - true| after the fault, / range


def scenario_of(run_dir: Path, known: set[str]) -> str:
    """runs/w10-fix1-spoof_pt201 -> spoof_pt201. Everything before the scenario is the run set."""
    for name in known:
        if run_dir.name.endswith(f"-{name}"):
            return name
    raise ValueError(f"{run_dir.name}: does not end in a scenario named in expected.csv")


def read_run(run_dir: Path, scenario: str, ranges: dict[str, Range]) -> Run:
    truth = sqlite3.connect(f"file:{run_dir / 'truth.db'}?mode=ro", uri=True)
    twin = sqlite3.connect(f"file:{run_dir / 'twin.db'}?mode=ro", uri=True)
    try:
        fault = truth.execute("SELECT MIN(ts) FROM events WHERE kind = 'fault_on'").fetchone()[0]
        end = truth.execute("SELECT MAX(ts) FROM truth").fetchone()[0] or 0.0
        hyps = [
            Hypothesis(i, n, m, c, s, json.loads(imp)["impacts"])
            for i, n, m, c, s, imp in twin.execute(
                "SELECT id, node, mode, confidence, since_ts, impact FROM hypotheses ORDER BY id")
        ]
        flag_count, first_flag = twin.execute(
            "SELECT COUNT(*), MIN(since_ts) FROM flags WHERE since_ts < ?", (end,)).fetchone()
        advice = {}
        for hid, src, acts, summ, cav, err in twin.execute(
            "SELECT hypothesis_id, source, actions, summary, caveats, error FROM advice ORDER BY id"
        ):
            advice[hid] = Advice(src, [a["id"] for a in json.loads(acts)], summ,
                                 json.loads(cav), err)
        start = fault if fault is not None else 0.0
        out_of_range = _out_of_range(truth, ranges, start)
        gap = _reported_gap(truth, twin, start, ranges)
    finally:
        truth.close()
        twin.close()
    return Run(run_dir.name, scenario, fault, end, hyps, flag_count, first_flag, advice,
               out_of_range, gap)


def _out_of_range(truth: sqlite3.Connection, ranges: dict[str, Range], start: float
                  ) -> dict[str, float]:
    found: dict[str, float] = {}
    streak: dict[str, tuple[float, int]] = {}
    for tag, ts, value in truth.execute(
        "SELECT tag, ts, value FROM truth WHERE ts >= ? ORDER BY ts", (start,)
    ):
        r = ranges.get(tag)
        if r is None or tag in found:
            continue
        if r.low <= value <= r.high:
            streak.pop(tag, None)
            continue
        first, n = streak.get(tag, (ts, 0))
        streak[tag] = (first, n + 1)
        if n + 1 >= OUT_OF_RANGE_S:
            found[tag] = first
    return found


def _reported_gap(truth: sqlite3.Connection, twin: sqlite3.Connection, start: float,
                  ranges: dict[str, Range]) -> dict[str, float]:
    """Tags whose reading the twin received differed from the truth by more than noise.

    Value: the largest |reported - true| as a fraction of the tag's normal range.
    """
    true = {(t, ts): v for t, ts, v in truth.execute(
        "SELECT tag, ts, value FROM truth WHERE ts >= ?", (start,))}
    gap: dict[str, float] = defaultdict(float)
    for tag, ts, value in twin.execute("SELECT tag, ts, value FROM readings WHERE ts >= ?",
                                       (start,)):
        t, r = true.get((tag, ts)), ranges.get(tag)
        if t is not None and r is not None:
            gap[tag] = max(gap[tag], abs(value - t) / (r.high - r.low))
    return {tag: g for tag, g in gap.items() if g > LIE_FRACTION}


# ---------- scoring ----------

@dataclass
class Score:
    run: str
    scenario: str
    detected: bool = False
    delay_s: float | None = None
    confidence: str = ""
    confidence_ok: bool = False
    false_alarms: list[str] = field(default_factory=list)
    impact_missing: list[str] = field(default_factory=list)  # expected, not predicted
    impact_unwanted: list[str] = field(default_factory=list)  # predicted, expected absent
    truth_equipment: list[str] = field(default_factory=list)  # left range in the truth log
    truth_not_predicted: list[str] = field(default_factory=list)
    advice_source: str = ""
    advice_error: str = ""
    actions: list[str] = field(default_factory=list)
    must_missing: list[str] = field(default_factory=list)
    should_present: list[str] = field(default_factory=list)
    first_ok: bool = False
    summary: str = ""
    caveats: list[str] = field(default_factory=list)
    reported_gap: dict[str, float] = field(default_factory=dict)

    @property
    def detection_pass(self) -> bool:
        return self.detected and self.confidence_ok and not self.false_alarms

    @property
    def impact_pass(self) -> bool:
        return not self.impact_missing and not self.impact_unwanted

    @property
    def advice_pass(self) -> bool:
        return bool(self.advice_source) and not self.must_missing


def score(run: Run, exp: Expected, exp_impact: list[ExpectedImpact],
          ranges: dict[str, Range]) -> Score:
    s = Score(run.name, run.scenario)
    live = [h for h in run.hypotheses if h.since_ts is not None and h.since_ts < run.end_ts]
    match = next((h for h in live if h.node == exp.node and h.mode == exp.mode), None)
    s.false_alarms = [f"{h.node} {h.mode} @{h.since_ts:g}" for h in live if h is not match]
    s.reported_gap = dict(run.reported_gap)

    if not exp.node:  # normal: nothing should open
        s.detected, s.confidence_ok = True, True
        s.truth_equipment = sorted({ranges[t].equipment for t in run.out_of_range})
        return s
    if match is None:
        return s

    s.detected = True
    s.delay_s = match.since_ts - run.fault_ts if run.fault_ts is not None else None
    s.confidence = match.confidence
    s.confidence_ok = CONFIDENCE[match.confidence] >= CONFIDENCE[exp.min_confidence]

    predicted = {(i["node"], i["effect"]) for i in match.impact}
    damaged = {i["node"] for i in match.impact if i["effect"] in DAMAGE}
    for e in exp_impact:
        if e.node == "*":
            hit = bool(damaged) if e.effect == "damage" else any(p[1] == e.effect
                                                                 for p in predicted)
        else:
            hit = (e.node, e.effect) in predicted
        label = f"{e.node} {e.effect}"
        if e.expected and not hit:
            s.impact_missing.append(label)
        elif not e.expected and hit:
            s.impact_unwanted.append(label)

    # Truth check: equipment that really left its normal range should be in the damage list.
    truth_eq = {ranges[t].equipment for t in run.out_of_range}
    s.truth_equipment = sorted(truth_eq)
    s.truth_not_predicted = sorted(truth_eq - damaged - {match.node})

    adv = run.advice.get(match.id)
    if adv is not None:
        s.advice_source, s.advice_error, s.actions = adv.source, adv.error, adv.actions
        s.summary, s.caveats = adv.summary, adv.caveats
        s.must_missing = [a for a in exp.must if a not in adv.actions]
        s.should_present = [a for a in exp.should if a in adv.actions]
        s.first_ok = not exp.first or any(a in adv.actions[:3] for a in exp.first)
    return s


# ---------- report ----------

def _ok(flag: bool) -> str:
    return "pass" if flag else "FAIL"


def report(scores: list[Score], ranges: dict[str, Range], runs: dict[str, Run]) -> str:
    lines = [
        "| Run | Detected | Delay s | Confidence | False alarms | Impact | Must missing | First |"
        " Source |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for s in scores:
        delay = "" if s.delay_s is None else f"{s.delay_s:g}"
        lines.append(
            f"| {s.run} | {_ok(s.detection_pass)} | {delay} | {s.confidence} | "
            f"{len(s.false_alarms)} | {_ok(s.impact_pass)} | {', '.join(s.must_missing) or '-'} | "
            f"{_ok(s.first_ok) if s.advice_source else '-'} | {s.advice_source or '-'} |"
        )
    for s in scores:
        r = runs[s.run]
        lines += ["", f"## {s.run}", ""]
        lines.append(f"- Fault at {r.fault_ts}, end {r.end_ts:g}. Flags: {r.flag_count}, "
                     f"first at {r.first_flag_ts}.")
        if s.false_alarms:
            lines.append(f"- False alarms: {'; '.join(s.false_alarms)}")
        if s.impact_missing:
            lines.append(f"- Impact missing: {'; '.join(s.impact_missing)}")
        if s.impact_unwanted:
            lines.append(f"- Impact not expected: {'; '.join(s.impact_unwanted)}")
        oor = ", ".join(f"{t} @{ts:g}" for t, ts in sorted(r.out_of_range.items(),
                                                            key=lambda x: x[1]))
        lines.append(f"- Truth, out of range: {oor or 'none'}")
        if s.truth_not_predicted:
            lines.append(f"- Truth, equipment not in the damage list: "
                         f"{', '.join(s.truth_not_predicted)}")
        if s.reported_gap:
            gaps = ", ".join(f"{t} {g:.0%}" for t, g in sorted(s.reported_gap.items()))
            lines.append(f"- Readings that lied (largest gap, % of normal range): {gaps}")
        if s.advice_source:
            lines.append(f"- Actions: {', '.join(s.actions)}")
            if s.should_present:
                lines.append(f"- Should present: {', '.join(s.should_present)}")
            if s.advice_error:
                lines.append(f"- Advisor note: {s.advice_error}")
            lines.append(f"- Summary (check by hand): {s.summary}")
            for c in s.caveats:
                lines.append(f"  - Caveat: {c}")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("runs", nargs="+", type=Path)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    expected, impact, ranges = load_expected(), load_expected_impact(), load_ranges()
    runs, scores = {}, []
    for d in args.runs:
        scenario = scenario_of(d, set(expected))
        run = read_run(d, scenario, ranges)
        runs[run.name] = run
        scores.append(score(run, expected[scenario], impact.get(scenario, []), ranges))
    text = report(scores, ranges, runs)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
