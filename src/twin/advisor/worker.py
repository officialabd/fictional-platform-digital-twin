"""Runs the advisor in a background thread so a slow LLM never holds up the twin.

The service submits requests and collects results on its own loop. Only the service thread
touches twin.db; this thread only calls the LLM.
"""

import queue
import threading
import time
from dataclasses import dataclass

import networkx as nx

from twin.advisor.catalog import Action
from twin.advisor.llm import Advice, Client, advise


@dataclass
class Request:
    hyp_id: int
    confidence: str
    ts: float | None
    context: dict
    actions: list[Action]


@dataclass
class Result:
    request: Request
    advice: Advice
    wall: float


class AdvisorWorker:
    def __init__(self, client: Client | None, G: nx.DiGraph) -> None:
        self.client = client
        self.G = G
        self.inbox: queue.Queue[Request | None] = queue.Queue()
        self.outbox: queue.Queue[Result] = queue.Queue()
        self.newest: dict[int, Request] = {}
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._loop, name="advisor", daemon=True)
        self.thread.start()

    def submit(self, request: Request) -> None:
        with self.lock:
            self.newest[request.hyp_id] = request
        self.inbox.put(request)

    def results(self) -> list[Result]:
        out = []
        while True:
            try:
                out.append(self.outbox.get_nowait())
            except queue.Empty:
                return out

    def close(self, timeout: float = 1.0) -> None:
        self.inbox.put(None)
        self.thread.join(timeout)

    def _loop(self) -> None:
        while (request := self.inbox.get()) is not None:
            with self.lock:
                if self.newest.get(request.hyp_id) is not request:
                    continue  # confidence rose again while this waited: only the newest counts
            advice = advise(self.client, request.context, request.actions, self.G)
            self.outbox.put(Result(request, advice, time.time()))
