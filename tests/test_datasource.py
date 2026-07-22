"""Datasource tests: synthetic determinism, normalization, factory, OpenCost parsing."""

from __future__ import annotations

import sys
import types

import pytest

from datasource import (
    NamespaceCost,
    OpenCostDataSource,
    SyntheticDataSource,
    build_datasource,
)


def test_synthetic_loads_all_namespaces():
    costs = SyntheticDataSource().fetch_costs()
    assert set(costs) == {
        "kube-system",
        "monitoring",
        "payments-api",
        "fraud-detection",
        "ledger",
        "customer-portal",
        "data-platform",
    }


def test_synthetic_is_deterministic():
    # Same file, same numbers, every time, the property tests rely on.
    a = SyntheticDataSource().fetch_costs()["payments-api"]
    b = SyntheticDataSource().fetch_costs()["payments-api"]
    assert a == b


def test_total_cost_is_sum_of_components():
    c = SyntheticDataSource().fetch_costs()["payments-api"]
    # 42.60 + 31.20 + 8.90 + 0 + 5.40 + 12.00
    assert c.total_cost == 100.10
    assert isinstance(c, NamespaceCost)


def test_factory_defaults_to_synthetic(monkeypatch):
    monkeypatch.delenv("DATA_SOURCE", raising=False)
    assert isinstance(build_datasource(), SyntheticDataSource)


def test_factory_selects_opencost(monkeypatch):
    monkeypatch.setenv("DATA_SOURCE", "opencost")
    ds = build_datasource()
    assert isinstance(ds, OpenCostDataSource)


def test_factory_rejects_unknown_source(monkeypatch):
    monkeypatch.setenv("DATA_SOURCE", "bigquery")
    with pytest.raises(ValueError):
        build_datasource()


def test_opencost_parsing(monkeypatch):
    """OpenCostDataSource must parse the {code, data:[{ns: {...}}]} shape and
    drop OpenCost's __idle__/__unallocated__ pseudo-namespaces."""

    class _FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "code": 200,
                "data": [
                    {
                        "payments-api": {
                            "cpuCost": 10.0,
                            "ramCost": 5.0,
                            "pvCost": 1.0,
                            "gpuCost": 0.0,
                            "networkCost": 2.0,
                            "loadBalancerCost": 2.0,
                        },
                        "__idle__": {"cpuCost": 99.0},
                    }
                ],
            }

    fake_requests = types.ModuleType("requests")
    fake_requests.get = lambda *a, **k: _FakeResponse()
    monkeypatch.setitem(sys.modules, "requests", fake_requests)

    costs = OpenCostDataSource("http://localhost:9003").fetch_costs()
    assert set(costs) == {"payments-api"}  # __idle__ filtered out
    assert costs["payments-api"].total_cost == 20.0
