"""The action catalog (data/actions.csv). The advisor can only suggest actions listed here.

A specific row matches one node and failure mode. A generic row matches a node type and mode
("cyber" matches any cyber node type). {node} and {equipment} are filled in from the graph,
so every tag in an action comes from the graph.
"""

import csv
import re
from dataclasses import dataclass
from pathlib import Path

import networkx as nx

from twin.impact import Mode
from twin.model import CYBER, DATA_DIR, NODE_TYPES

ACTIONS_CSV = DATA_DIR / "actions.csv"
COLUMNS = {"id", "node", "node_type", "mode", "priority", "action", "why"}
CYBER_TYPE = "cyber"


# Words that look like a graph node: tags (PT201, LSHH201) or ids with an underscore (DCS_Export)
NAME_LIKE = re.compile(r"\b(?:[A-Z]{1,5}\d{3}|[A-Z][A-Za-z]*_[A-Za-z_]+)\b")


def unknown_names(text: str, G: nx.DiGraph) -> set[str]:
    """Node-like words in the text that are not in the graph, e.g. an invented valve."""
    return {m for m in NAME_LIKE.findall(text) if m not in G}


@dataclass(frozen=True)
class Action:
    id: str
    priority: int
    text: str
    why: str
    specific: bool


@dataclass(frozen=True)
class _Row:
    id: str
    node: str
    node_type: str
    mode: Mode
    priority: int
    action: str
    why: str


class Catalog:
    def __init__(self, G: nx.DiGraph, path: Path = ACTIONS_CSV) -> None:
        self.G = G
        self.rows = self._load(path)

    def _load(self, path: Path) -> list[_Row]:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            if set(reader.fieldnames or []) != COLUMNS:
                raise ValueError(f"{path.name}: columns must be {sorted(COLUMNS)}")
            rows = [self._row(r) for r in reader]
        ids = [r.id for r in rows]
        if len(ids) != len(set(ids)):
            raise ValueError(f"{path.name}: duplicate action ids")
        return rows

    def _row(self, r: dict) -> _Row:
        node, node_type = r["node"].strip(), r["node_type"].strip()
        if bool(node) == bool(node_type):
            raise ValueError(f"action {r['id']}: set exactly one of node and node_type")
        if node and node not in self.G:
            raise ValueError(f"action {r['id']}: unknown node {node}")
        if node_type and node_type not in NODE_TYPES | {CYBER_TYPE}:
            raise ValueError(f"action {r['id']}: unknown node type {node_type}")
        return _Row(r["id"], node, node_type, Mode(r["mode"]), int(r["priority"]),
                    r["action"], r["why"])

    def _matches_type(self, row: _Row, node_type: str) -> bool:
        if row.node_type == CYBER_TYPE:
            # Controllers have their own generic rows, so they do not get the cyber ones too
            return node_type in CYBER and not any(
                r.node_type == node_type and r.mode == row.mode for r in self.rows)
        return row.node_type == node_type

    def candidates(self, node: str, mode: Mode) -> list[Action]:
        """Specific rows first, then generic rows, each in priority order."""
        d = self.G.nodes[node]
        fill = {"node": node, "equipment": d.get("equipment") or node}
        specific = sorted((r for r in self.rows if r.node == node and r.mode == mode),
                          key=lambda r: r.priority)
        generic = sorted((r for r in self.rows if r.node_type and r.mode == mode
                          and self._matches_type(r, d["type"])), key=lambda r: r.priority)
        return [Action(r.id, r.priority, r.action.format(**fill), r.why.format(**fill),
                       bool(r.node)) for r in specific + generic]


def lead_action(actions: list[Action]) -> Action | None:
    """The agreed first step: the case's own priority 1 row. None when only generic rows match.
    Candidates come specific first, in priority order, so it can only be the first one."""
    if actions and actions[0].specific and actions[0].priority == 1:
        return actions[0]
    return None
