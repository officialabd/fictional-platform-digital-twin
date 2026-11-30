"""Action catalog: every hypothesis monitoring can raise gets actions, all names are real."""

import pytest

from twin import config
from twin.advisor.catalog import Catalog, unknown_names
from twin.impact import Mode
from twin.model import load_graph, reporter_of


@pytest.fixture(scope="module")
def G():
    return load_graph()


@pytest.fixture(scope="module")
def catalog(G):
    return Catalog(G)


def raisable(G) -> list[tuple[str, Mode]]:
    """Every (node, mode) monitoring can raise a hypothesis for (see monitoring.py)."""
    sensors = [n for n, t in G.nodes(data="type") if t == "sensor"]
    out = [(s, Mode.WRONG_READINGS) for s in sensors]
    out += [(a, Mode.LOST_CONTROL) for a in config.LOOPS]
    out += [("Instrument_Air", Mode.LOST), ("Compressor", Mode.STOPPED),
            ("Export_Pumps", Mode.STOPPED), (config.SATELLITE_LINK, Mode.DOWN)]
    out += [(c, Mode.DOWN) for c in set(reporter_of(G).values())]
    return out


def test_every_raisable_hypothesis_has_actions(G, catalog):
    for node, mode in raisable(G):
        assert catalog.candidates(node, mode), f"no actions for {node} {mode}"


def test_every_name_in_the_catalog_is_in_the_graph(G, catalog):
    for node, mode in raisable(G):
        for a in catalog.candidates(node, mode):
            assert not unknown_names(a.text + " " + a.why, G), a.id


def test_specific_rows_come_first_then_generic(catalog):
    ids = [a.id for a in catalog.candidates("PT201", Mode.WRONG_READINGS)]
    assert ids[:4] == ["S-PT201-1", "S-PT201-2", "S-PT201-3", "S-PT201-4"]
    assert ids[4:] == ["G-SEN-1", "G-SEN-2", "G-SEN-3"]


def test_placeholders_are_filled_from_the_graph(catalog):
    first = catalog.candidates("LT301", Mode.WRONG_READINGS)[0]
    assert first.text.startswith("Treat LT301 as untrusted and confirm Scrubber conditions")
    assert "{" not in first.text


def test_controller_gets_controller_rows_not_cyber_rows(catalog):
    ids = {a.id for a in catalog.candidates("DCS_Export", Mode.DOWN)}
    assert "G-CTL-1" in ids and "G-CYB-1" not in ids


def test_unknown_names_catches_invented_tags(G):
    assert unknown_names("Close XV999 and check Gas_Compressor", G) == {"XV999", "Gas_Compressor"}
    assert unknown_names("Close SDV101 and open BDV201 on DCS_Separation", G) == set()


def test_bad_catalog_is_rejected(G, tmp_path):
    path = tmp_path / "actions.csv"
    path.write_text("id,node,node_type,mode,priority,action,why\n"
                    "X-1,XV999,,down,1,Do it,Because\n")
    with pytest.raises(ValueError, match="unknown node"):
        Catalog(G, path)
