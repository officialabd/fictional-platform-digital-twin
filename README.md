# Fictional Platform Digital Twin

If part of an offshore platform is attacked or fails, what else breaks, and what should the operator do?

Two programs live in this repo, and data flows one way between them:

- `src/simulator` plays the platform (Purdue levels 0 to 3) and publishes sensor readings.
- `src/twin` watches those readings and reasons about the platform: graph model, data sync,
  monitoring, impact analysis, a Streamlit dashboard and an LLM advisor.
- `src/shared` holds only the message format.

The simulator and the twin never import each other, and the twin never sees true values.

## Setup

```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
pip install -e .
```

The advisor uses a local LLM through [Ollama](https://ollama.com). Install it, then:

```
ollama pull qwen3.5:9b
```

Without Ollama everything still runs; the advisor then shows the standard catalog actions only.

## Run

Start the broker, Ollama and the dashboard once (Docker Desktop and the Ollama app must be
running), then start as many runs as you like:

```
docker compose up -d
streamlit run src/twin/dashboard/app.py
python scripts/run.py --scenario spoof_pt201 --speed 20 --duration 900
```

`scripts/run.py` names the run after the date and time (e.g. `20261120-143000`), starts the twin,
waits until it is subscribed, then starts the simulator. When the simulator ends it waits for any
advice still being written, then stops the twin. Pick the run in the dashboard sidebar (newest
first; reload the page to see a new run).

| Option | Meaning |
| --- | --- |
| `--scenario` | `normal`, `spoof_pt201`, `vendor_remote_access`, `instrument_air_loss`, `satellite_link_loss`, `it_ransomware`, `dcs_separation_offline` |
| `--speed` | Simulated seconds per second. At 20 a 900 s run lasts 45 s; use 1 or 2 to watch it live |
| `--duration` | Simulated seconds |
| `--seed` | Fix the sensor noise, to repeat a run exactly |
| `--run-id` | Name the run instead of using the date and time |
| `--no-llm` | Advisor shows catalog actions only, without asking the LLM. Fast |
| `--drain` | Max seconds to wait for pending advice after the simulator ends (default 180) |

Scenarios are switched on here, in the simulator, never from the dashboard.

A run that ends while the launcher waits for advice often gets a last "Satellite_Link down" at
the final tick: the twin sees data stop and cannot tell a finished run from a lost link. Ignore
hypotheses opened at the simulator's last tick.

Each run gets one folder, `runs/<run-id>/`:

| File | Written by | Holds |
| --- | --- | --- |
| `sim.db` | simulator | Platform historian: the reported readings, which are what gets sent to shore |
| `truth.db` | simulator | True values and events, used only for Week 10 validation |
| `twin.db` | twin | Every reading the twin received (duplicates dropped), its flags, suspected failures, advice and the operator's decisions |

The twin never opens `sim.db` or `truth.db`.

### Run each side by hand

The twin only receives readings published after it connects, so start it first, with the same id:

```
python -m twin.service --run-id demo            # add --no-llm to skip the LLM
python -m simulator.main --run-id demo --scenario spoof_pt201 --speed 20 --duration 900
```

The simulator alone also works. If the broker is not reachable the run still finishes and stores
everything, it just sends nothing.

### Simulator layout

| File | Job |
| --- | --- |
| `config.py` | Every setting. The reasoning is in `docs/simulator_parameters_explanation.md` (kept outside git) |
| `process.py` | Mass balance: valves set flows, flows change levels and pressures |
| `sensors.py` | True value to reported value: noise and spoofing |
| `control.py` | DCS control loops and SIS trips |
| `faults.py`, `scenarios.py` | What can go wrong, and the named schedules that switch it on |
| `plant.py` | Wires the parts above into one tick |
| `storage.py` | Historian and truth log |
| `forwarder.py` | Store and forward: resends what the broker has not acknowledged |
| `mqtt_link.py` | The MQTT connection |
| `main.py` | Command line and tick loop |

## Twin

After a link loss the backlog arrives in order but slower than real time. The twin estimates
how far behind live it is (from the data pace before the outage) and shows a "catching up"
warning until it is current.

### Advisor

When monitoring suspects a failure, and again when its confidence goes up, the advisor asks the
local LLM to explain it and to pick, order and justify actions from `data/actions.csv`. It runs
in a background thread, so a slow answer (20 to 30 s, about 70 s for the first call while the
model loads) never holds up the twin.

- The LLM can only choose catalog actions. An action id it makes up is dropped; an answer that
  names a tag not in the graph, or has no valid action, is replaced by the catalog actions in
  priority order. The dashboard says which happened.
- The dashboard's Overview tab shows the advice under each suspected failure, with Approve and
  Reject per action. A decision is only logged in `twin.db` (the one table the dashboard
  writes). Nothing is ever sent to the platform.
- Every prompt and raw answer is stored, for Week 10 validation.
- Model, URL and timeout are in `src/twin/config.py`.

To draw the asset graph on its own: `python -m twin.main` (writes `outputs/asset_graph.html`).

### Twin layout

| File | Job |
| --- | --- |
| `config.py` | Twin settings and facility knowledge (loop inputs, trip targets, thresholds, map) |
| `model.py` | Loads the asset graph from `data/` |
| `impact.py` | Impact analysis: given a node and how it fails, what else is affected (Rules 1 to 13, plus V) |
| `sync.py` | MQTT subscriber |
| `store.py` | twin.db: readings, flags, suspected failures, advice, decisions |
| `monitoring.py` | Range, trip, stale, frozen, jump and physics checks; suspected failures |
| `service.py` | Runs sync, monitoring and the advisor, records to twin.db |
| `advisor/` | `catalog.py` (actions.csv), `context.py` (what the LLM is told), `llm.py` (Ollama, checks, fallback), `worker.py` (background thread) |
| `dashboard/` | Streamlit app: overview with advisor, graph with what-if, sensors, impact, map |
| `main.py` | Draws the asset graph as an HTML page |
| `graph_builder.py`, `graph_visualizer.py`, `edge_router.py`, `graph_click.js` | Build and draw the graph |
| `load_neo4j.py` | Copies the graph into Neo4j (optional, needs `NEO4J_PASSWORD` in `.env`) |

## Message format

One message per reading on topic `platform/<TAG>`, QoS 1. `ts` is simulated seconds since the run started.

```json
{"tag": "LT201", "ts": 412.0, "value": 51.3}
```

## Tests

```
pytest
ruff check src tests scripts
```

Tests never call Ollama; they use a fake LLM.
