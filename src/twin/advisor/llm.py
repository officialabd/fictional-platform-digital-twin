"""Asks the local LLM for advice and checks the answer.

The LLM may only pick actions from the candidates it is given. A picked action that is not a
candidate is dropped (and logged); the rest of the answer is kept. An answer that names a node
not in the graph, or has no valid action left, is thrown away and the catalog fallback is used.
"""

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

import networkx as nx

from twin import config
from twin.advisor.catalog import Action, lead_action, unknown_names

SYSTEM = """You are an advisor for the operators of an offshore oil and gas platform.
A digital twin onshore has detected a suspected failure. Explain it and suggest what to do.

Rules:
- You only advise. You cannot act. A human approves or rejects every action.
- Pick actions only from candidate_actions, by id. Leave out any that do not fit this case,
  and leave out a general action that repeats a more specific one. Put the most urgent first.
- A candidate marked "first": true is the agreed first step for this case. Always keep it, as
  the first action.
- For each action, give a short reason tied to this case: the readings, flags or damage given.
- The hypothesis may be wrong. Word the summary as "if this hypothesis holds" and state the
  confidence. Readings can be wrong or stale: say so when it matters.
- Use only tag and node names that appear in the input. Never invent equipment or values.
- caveats: what the operator should be careful about or check first. Can be empty.
- Plain words, short sentences. Answer in JSON only."""

SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "string"}, "reason": {"type": "string"}},
                "required": ["id", "reason"],
            },
        },
        "caveats": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "actions", "caveats"],
}


class AdviceError(ValueError):
    """The LLM answer cannot be used."""


@dataclass
class Advice:
    summary: str
    actions: list[dict]  # [{id, text, reason}] in the order to do them
    caveats: list[str]
    source: str  # llm or fallback
    model: str = ""
    raw: str = ""
    error: str = ""
    latency_s: float = 0.0
    prompt: str = field(default="", repr=False)


class Client(Protocol):
    model: str

    def chat(self, system: str, user: str, schema: dict) -> str: ...


class OllamaClient:
    def __init__(self, url: str = config.OLLAMA_URL, model: str = config.ADVISOR_MODEL,
                 timeout_s: float = config.ADVISOR_TIMEOUT_S) -> None:
        self.url = url.rstrip("/")
        self.model = model
        self.timeout_s = timeout_s

    def chat(self, system: str, user: str, schema: dict) -> str:
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "format": schema,
            "stream": False,
            "think": False,
            "options": {"temperature": config.ADVISOR_TEMPERATURE, "seed": config.ADVISOR_SEED,
                        "num_ctx": config.ADVISOR_CONTEXT_TOKENS},
        }
        req = urllib.request.Request(f"{self.url}/api/chat", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            return json.loads(resp.read())["message"]["content"]

    def available(self) -> str | None:
        """None when Ollama answers and has the model, else the reason it cannot be used."""
        try:
            with urllib.request.urlopen(f"{self.url}/api/tags", timeout=3) as resp:
                names = {m["name"] for m in json.loads(resp.read())["models"]}
        except (urllib.error.URLError, OSError, ValueError) as e:
            return f"Ollama not reachable at {self.url}: {e}"
        if self.model not in names:
            return f"model {self.model} not pulled. Run: ollama pull {self.model}"
        return None


def user_message(context: dict) -> str:
    return json.dumps(context, indent=1, default=str)


def parse(raw: str, actions: list[Action],
          G: nx.DiGraph) -> tuple[str, list[dict], list[str], list[str]]:
    """summary, actions, caveats, and the ids dropped because they are not candidates."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise AdviceError(f"not JSON: {e}") from e
    if not isinstance(data, dict):
        raise AdviceError("not a JSON object")
    summary, picks, caveats = data.get("summary"), data.get("actions"), data.get("caveats", [])
    if isinstance(caveats, str):  # small models sometimes give one caveat as plain text
        caveats = [caveats]
    if not isinstance(summary, str) or not summary.strip():
        raise AdviceError("no summary")
    if not isinstance(picks, list) or not picks:
        raise AdviceError("no actions")
    if not isinstance(caveats, list) or not all(isinstance(c, str) for c in caveats):
        raise AdviceError("caveats must be a list of text")
    by_id = {a.id: a for a in actions}
    out, seen, dropped = [], set(), []
    for p in picks:
        if not isinstance(p, dict) or not isinstance(p.get("reason"), str):
            raise AdviceError("each action needs an id and a reason")
        if p.get("id") not in by_id:
            dropped.append(str(p.get("id")))  # never shown: the operator sees catalog rows only
            continue
        if p["id"] in seen:
            continue  # a repeat adds nothing
        seen.add(p["id"])
        out.append({"id": p["id"], "text": by_id[p["id"]].text, "reason": p["reason"].strip()})
    if not out:
        raise AdviceError(f"no known action ids, dropped: {', '.join(dropped)}")
    text = " ".join([summary, *caveats, *(p["reason"] for p in out)])
    invented = unknown_names(text, G)
    if invented:
        raise AdviceError(f"names not in the graph: {', '.join(sorted(invented))}")
    return summary.strip(), out, [c.strip() for c in caveats if c.strip()], dropped


def pin_lead(picked: list[dict], actions: list[Action]) -> str:
    """Put the lead action first, adding it if the LLM left it out. Returns a note, or ""."""
    lead = lead_action(actions)
    if lead is None or picked[0]["id"] == lead.id:
        return ""
    for i, p in enumerate(picked):
        if p["id"] == lead.id:
            picked.insert(0, picked.pop(i))
            return f"moved {lead.id} first"
    picked.insert(0, {"id": lead.id, "text": lead.text, "reason": lead.why})
    return f"added {lead.id} first"


def fallback(actions: list[Action], why: str, hypothesis: dict) -> Advice:
    """The catalog rows in priority order, with their own reasons. Used when the LLM fails.
    hypothesis is the hypothesis part of the context."""
    summary = (f"Suspected {hypothesis['failure_mode'].replace('_', ' ')} on {hypothesis['node']} "
               f"({hypothesis['confidence']} confidence). Advisor unavailable, showing the "
               "standard actions for this case.")
    return Advice(summary, [{"id": a.id, "text": a.text, "reason": a.why} for a in actions], [],
                  source="fallback", error=why)


def advise(client: Client | None, context: dict, actions: list[Action], G: nx.DiGraph) -> Advice:
    """Never raises: any failure gives the fallback, with the reason in Advice.error."""
    prompt = user_message(context)
    if client is None:
        advice = fallback(actions, "advisor disabled", context["hypothesis"])
        advice.prompt = prompt
        return advice
    start = time.monotonic()
    raw = ""
    try:
        raw = client.chat(SYSTEM, prompt, SCHEMA)
        summary, picked, caveats, dropped = parse(raw, actions, G)
        notes = [f"dropped unknown action ids: {', '.join(dropped)}"] if dropped else []
        notes += [n for n in [pin_lead(picked, actions)] if n]
        advice = Advice(summary, picked, caveats, source="llm", error="; ".join(notes))
    except Exception as e:  # network, timeout, bad answer: the operator still gets something
        advice = fallback(actions, f"{type(e).__name__}: {e}", context["hypothesis"])
    advice.model, advice.raw, advice.prompt = client.model, raw, prompt
    advice.latency_s = round(time.monotonic() - start, 2)
    return advice
