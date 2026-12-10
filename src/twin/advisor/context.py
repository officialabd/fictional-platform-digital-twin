"""What the advisor is told about one hypothesis. Only what the twin itself has: readings it
received, its flags and its own analysis. Never true values.

Kept short so a small local model stays focused: only the tags tied to the hypothesis.
"""

import networkx as nx

from twin import config
from twin.advisor.catalog import NAME_LIKE, Action, lead_action
from twin.impact import ImpactResult
from twin.model import FIELD
from twin.store import Latest


def _evidence_nodes(evidence: str) -> set[str]:
    """Evidence is "node check, node check"."""
    return {part.split()[0] for part in evidence.split(", ") if part.strip()}


def relevant_tags(G: nx.DiGraph, node: str, evidence: str, impact: ImpactResult,
                  flags: list[dict], actions: list[Action]) -> list[str]:
    """Tags worth showing: the hypothesis node, its evidence, flagged tags, damaged tags,
    sensors on damaged equipment, and tags the candidate actions mention."""
    found = {node} | _evidence_nodes(evidence) | {f["node"] for f in flags}
    damaged = {i.node for i in impact.damage}
    found |= damaged
    found |= {n for n, d in G.nodes(data=True) if d.get("equipment") in damaged | {node}}
    for a in actions:
        found |= set(NAME_LIKE.findall(a.text))
    return sorted(n for n in found if n in G and G.nodes[n]["type"] in FIELD)


def _reading(G: nx.DiGraph, tag: str, item: Latest | None, now: float) -> dict:
    d = G.nodes[tag]
    row = {"tag": tag, "name": d["name"], "unit": d.get("unit")}
    if d.get("normal_min") is not None:
        row["normal"] = f"{d['normal_min']:g} to {d['normal_max']:g}"
    if item is None:
        row["value"] = None
        return row
    age = item.age(now)
    row["value"] = round(item.value, 2)
    row["age_s"] = round(age, 1)
    row["stale"] = age > config.STALE_S
    return row


def build(G: nx.DiGraph, hypothesis: dict, impact: dict, flags: list[dict],
          latest: dict[str, Latest], now: float, actions: list[Action]) -> dict:
    """hypothesis has node, mode, confidence, evidence. impact is ImpactResult.to_dict()."""
    node = hypothesis["node"]
    result = ImpactResult.from_dict(impact)
    lead = lead_action(actions)
    tags = relevant_tags(G, node, hypothesis["evidence"], result, flags, actions)
    described = [node] + sorted({i.node for i in result.damage} - {node})
    return {
        "hypothesis": {
            "node": node,
            "node_name": G.nodes[node]["name"],
            "failure_mode": str(hypothesis["mode"]),
            "confidence": hypothesis["confidence"],
            "evidence": hypothesis["evidence"],
        },
        "damage": [{"node": i.node, "effect": str(i.effect), "rule": i.rule,
                    "path": " > ".join(result.path_to(i.node))} for i in result.damage],
        "hidden_from_view": sorted(i.node for i in result.visibility),
        "active_flags": [{"node": f["node"], "check": f["check_name"],
                          "severity": f["severity"], "detail": f["detail"]} for f in flags],
        "readings": [_reading(G, t, latest.get(t), now) for t in tags],
        "nodes": {n: G.nodes[n]["description"] for n in described},
        "candidate_actions": [
            {"id": a.id, "action": a.text, "why": a.why} | ({"first": True} if a is lead else {})
            for a in actions
        ],
    }
