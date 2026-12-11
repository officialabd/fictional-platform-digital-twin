"""Guards the hard rules that keep the simulator and the twin apart."""

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
FORBIDDEN_IMPORTS = {
    "simulator": {"twin", "validation"},
    "twin": {"simulator", "validation"},
    "shared": {"simulator", "twin", "validation"},
    # Validation reads the run's files after it ends. It depends on neither program.
    "validation": {"simulator", "twin"},
}


def python_files(package: str) -> list[Path]:
    return list((SRC / package).rglob("*.py"))


def imported_packages(path: Path) -> set[str]:
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module.split(".")[0])
    return names


@pytest.mark.parametrize("package, forbidden", FORBIDDEN_IMPORTS.items())
def test_packages_never_import_each_other(package, forbidden):
    for path in python_files(package):
        assert not imported_packages(path) & forbidden, path


def test_simulator_does_not_read_the_graph_data():
    for path in python_files("simulator"):
        source = path.read_text(encoding="utf-8")
        assert "nodes.csv" not in source and "edges.csv" not in source, path


def test_only_mqtt_link_knows_about_mqtt():
    for path in python_files("simulator"):
        if path.name != "mqtt_link.py":
            assert "paho" not in imported_packages(path), path


def test_twin_does_not_touch_the_truth_log():
    for path in python_files("twin"):
        assert "truth.db" not in path.read_text(encoding="utf-8"), path


def test_twin_only_reads_its_own_database():
    for path in python_files("twin"):
        assert "sim.db" not in path.read_text(encoding="utf-8"), path


def test_launcher_runs_both_sides_without_importing_them():
    launcher = SRC.parent / "scripts" / "run.py"
    assert not imported_packages(launcher) & {"simulator", "twin", "shared"}


def test_launcher_scenario_list_matches_the_simulator():
    import importlib.util

    from simulator.scenarios import SCENARIOS

    spec = importlib.util.spec_from_file_location("run", SRC.parent / "scripts" / "run.py")
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    assert sorted(launcher.SCENARIOS) == sorted(SCENARIOS)
