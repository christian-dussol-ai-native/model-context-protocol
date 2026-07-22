"""CostService tests, including the dependency-rule checks.

The service must be usable WITHOUT MCP present. Two tests enforce the invariant:
a source grep (matches the README's `grep` claim) and a subprocess import that
asserts fastmcp never loads when the inner layers are imported.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from cost_service import ClusterCost, CostService, NamespaceNotFound
from datasource import SyntheticDataSource

_SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture
def service() -> CostService:
    # Constructed straight from a datasource, no MCP, no policy, no audit.
    return CostService(SyntheticDataSource())


def test_list_namespaces_is_sorted(service):
    ns = service.list_namespaces()
    assert ns == sorted(ns)
    assert "payments-api" in ns


def test_get_cost_returns_breakdown(service):
    cost = service.get_cost("payments-api")
    assert cost.total_cost == 100.10
    assert cost.cpu_cost == 42.60


def test_get_cost_unknown_namespace_raises(service):
    with pytest.raises(NamespaceNotFound):
        service.get_cost("does-not-exist")


def test_cluster_cost_reconciles_with_parts(service):
    cluster = service.get_cluster_cost()
    assert isinstance(cluster, ClusterCost)
    assert cluster.namespace_count == 7
    # The cluster total equals the sum of every namespace total.
    per_ns_total = sum(
        service.get_cost(n).total_cost for n in service.list_namespaces()
    )
    assert cluster.total_cost == round(per_ns_total, 2)


# --- Dependency rule ---------------------------------------------------------


def test_inner_layers_do_not_import_fastmcp_in_source():
    """grep-equivalent of `grep "from fastmcp\\|import fastmcp" src/`: only
    server.py may IMPORT fastmcp. Prose mentions in docstrings are fine; actual
    import statements in an inner layer are the violation."""
    import re

    import_pattern = re.compile(r"^\s*(from\s+fastmcp|import\s+fastmcp)", re.MULTILINE)
    for py in _SRC.glob("*.py"):
        if py.name == "server.py":
            continue
        assert not import_pattern.search(py.read_text(encoding="utf-8")), (
            f"{py.name} must not import fastmcp (dependency rule)"
        )


def test_cost_service_importable_without_fastmcp():
    """Importing the inner layers must not pull fastmcp into sys.modules."""
    code = (
        "import sys; import datasource, cost_service, policy, audit; "
        "assert 'fastmcp' not in sys.modules, 'fastmcp leaked into inner layers'; "
        "print('ok')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONPATH": str(_SRC)},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout
