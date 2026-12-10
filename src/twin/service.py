"""The twin service: data sync and monitoring, writing everything to twin.db.

Usually started by scripts/run.py, which gives the twin and the simulator the same run id.
By hand, start it before the simulator:
    python -m twin.service --run-id demo
    python -m simulator.main --run-id demo --scenario spoof_pt201 --speed 20 --duration 900

twin.db is created only once the broker confirms the subscription, so a launcher can wait for
the file before it starts the simulator.
"""

import argparse
import logging
import time
from dataclasses import asdict

import networkx as nx

from twin.advisor import context
from twin.advisor.catalog import Catalog
from twin.advisor.llm import OllamaClient
from twin.advisor.worker import AdvisorWorker, Request
from twin.impact import analyze
from twin.model import load_graph
from twin.monitoring import CONFIDENCE, Event, Monitor
from twin.store import TwinStore, run_db
from twin.sync import Subscriber

log = logging.getLogger("twin")

LOOP_S = 0.2
WALL_STEP_S = 1.0
SUBSCRIBE_TIMEOUT_S = 10.0


class Recorder:
    """Writes monitoring events to the store. A new hypothesis gets its impact analysis, and
    the advisor is asked about it. It is asked again only when the confidence goes up."""

    def __init__(self, G: nx.DiGraph, store: TwinStore,
                 advisor: AdvisorWorker | None = None) -> None:
        self.G = G
        self.store = store
        self.advisor = advisor
        self.catalog = Catalog(G) if advisor else None
        self.flag_ids: dict[tuple[str, str], int] = {}
        self.hyp_ids: dict[tuple[str, str], int] = {}
        self.hyp_state: dict[int, tuple[dict, str]] = {}  # id -> (impact, confidence)

    def _ask(self, hyp_id: int, e: Event, wall: float) -> None:
        impact, confidence = self.hyp_state[hyp_id]
        actions = self.catalog.candidates(e.node, e.mode)
        hyp = {"node": e.node, "mode": e.mode, "confidence": confidence, "evidence": e.evidence}
        ctx = context.build(self.G, hyp, impact, self.store.flags(), self.store.latest(), wall,
                            actions)
        self.advisor.submit(Request(hyp_id, confidence, e.ts, ctx, actions))

    def save_advice(self) -> None:
        if self.advisor is None:
            return
        for r in self.advisor.results():
            self.store.add_advice(r.request.hyp_id, r.request.confidence, r.request.ts, r.wall,
                                  asdict(r.advice))
            log.info("advice for hypothesis %s: %s (%.1f s)%s", r.request.hyp_id,
                     r.advice.source, r.advice.latency_s,
                     f", {r.advice.error}" if r.advice.error else "")

    def apply(self, events: list[Event], wall: float) -> None:
        for e in events:
            if e.kind == "flag_open":
                self.flag_ids[(e.node, e.check)] = self.store.open_flag(
                    e.node, e.check, e.severity, e.detail, e.ts, wall)
                log.info("t=%s flag %s %s: %s", e.ts, e.node, e.check, e.detail)
            elif e.kind == "flag_update":
                self.store.update_flag(self.flag_ids[(e.node, e.check)], e.detail)
            elif e.kind == "flag_close":
                self.store.close_flag(self.flag_ids.pop((e.node, e.check)), e.ts, wall)
            elif e.kind == "hyp_open":
                # The twin cannot know whether the firewall held, so it assumes it did
                impact = analyze(self.G, e.node, e.mode, firewall_holds=True).to_dict()
                hyp_id = self.store.open_hypothesis(
                    e.node, e.mode, e.evidence, e.confidence, impact, e.ts, wall)
                self.hyp_ids[(e.node, e.mode)] = hyp_id
                self.hyp_state[hyp_id] = (impact, e.confidence)
                log.info("t=%s suspected %s %s (%s): %s", e.ts, e.node, e.mode, e.confidence,
                         e.evidence)
                if self.advisor:
                    self._ask(hyp_id, e, wall)
            elif e.kind == "hyp_update":
                hyp_id = self.hyp_ids[(e.node, e.mode)]
                self.store.update_hypothesis(hyp_id, e.evidence, e.confidence)
                impact, old = self.hyp_state[hyp_id]
                self.hyp_state[hyp_id] = (impact, e.confidence)
                if self.advisor and CONFIDENCE[e.confidence] > CONFIDENCE[old]:
                    self._ask(hyp_id, e, wall)
            elif e.kind == "hyp_close":
                hyp_id = self.hyp_ids.pop((e.node, e.mode))
                self.store.close_hypothesis(hyp_id, e.ts, wall)
                self.hyp_state.pop(hyp_id, None)
                log.info("t=%s cleared %s %s", e.ts, e.node, e.mode)


def run(sub: Subscriber, store: TwinStore, monitor: Monitor, recorder: Recorder) -> None:
    last_wall_step = 0.0
    while True:
        events = []
        # Oldest first, so a backfill after a link loss is checked in order
        for reading, at in sorted(sub.drain(), key=lambda item: item[0].ts):
            if store.add_reading(reading, at):  # False for a duplicate
                events += monitor.feed(reading, at)
        now = time.time()
        if now - last_wall_step >= WALL_STEP_S:
            events += monitor.wall_step(now)
            last_wall_step = now
        recorder.apply(events, now)
        recorder.save_advice()
        store.commit()
        time.sleep(LOOP_S)


def main() -> None:
    parser = argparse.ArgumentParser(description="Twin service: data sync and monitoring")
    parser.add_argument("--run-id", required=True, help="the same id the simulator run uses")
    parser.add_argument("--broker-host", default="localhost")
    parser.add_argument("--broker-port", type=int, default=1883)
    parser.add_argument("--no-llm", action="store_true",
                        help="advisor shows the catalog actions only, without asking the LLM")
    args = parser.parse_args()

    path = run_db(args.run_id)
    if path.exists():
        parser.error(f"{path} already exists, choose another --run-id")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    G = load_graph()
    sub = Subscriber(args.broker_host, args.broker_port, client_id=f"twin-{args.run_id}")
    if not sub.subscribed.wait(SUBSCRIBE_TIMEOUT_S):
        sub.close()
        raise SystemExit(f"no broker at {args.broker_host}:{args.broker_port}. "
                         "Is it running? docker compose up -d")
    client = None if args.no_llm else OllamaClient()
    if client is not None and (problem := client.available()):
        log.warning("%s. Advice will fall back to the catalog until this is fixed.", problem)
    advisor = AdvisorWorker(client, G)
    store = TwinStore(path)
    log.info("twin for run %s, writing %s", args.run_id, path)
    try:
        run(sub, store, Monitor(G), Recorder(G, store, advisor))
    except KeyboardInterrupt:
        log.info("stopped")
    finally:
        advisor.close()
        sub.close()
        store.commit()
        store.close()


if __name__ == "__main__":
    main()
