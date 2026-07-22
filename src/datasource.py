"""Data sources for Kubernetes cost data.

WHY THIS MODULE EXISTS
----------------------
The server must be runnable two ways: against a real OpenCost deployment, and
completely offline against static synthetic data (so anyone can clone the repo
and run it in under two minutes, with no cluster). Both needs are the *same*
question, "what does each namespace cost?", asked of a different backend.

So this module defines ONE abstraction, ``DataSource``, and two implementations
behind it. ``CostService`` (the business logic) depends only on the abstraction
and never learns which backend answered. Swapping ``DATA_SOURCE=synthetic`` for
``DATA_SOURCE=opencost`` changes nothing upstream.

DEPENDENCY RULE
---------------
This is the innermost layer. It imports NOTHING from the project's outer layers
(no ``cost_service``, no ``policy``, no ``audit``, and above all no ``fastmcp``).
The one-way import flow ``server -> policy/audit -> cost_service -> datasource``
is what keeps the whole stack reusable by a future agent or harness.
"""

from __future__ import annotations

import json
import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Dict

# requests is only needed for the real OpenCost backend. It is imported lazily
# inside OpenCostDataSource so that synthetic mode has zero third-party runtime
# dependencies and stays fully offline.

_SYNTHETIC_DATA_PATH = Path(__file__).with_name("synthetic_data.json")

# The cost component fields, shared by both backends. Keeping this list in one
# place means adding a cost dimension (e.g. a new cloud charge) is a one-line
# change that both data sources and the normalizer pick up.
_COST_FIELDS = (
    "cpuCost",
    "ramCost",
    "pvCost",
    "gpuCost",
    "networkCost",
    "loadBalancerCost",
)


@dataclass(frozen=True)
class NamespaceCost:
    """The normalized cost of a single Kubernetes namespace.

    WHY A FROZEN DATACLASS: cost readings are values, not entities. They are
    immutable snapshots, read-only by construction, which quietly reinforces
    the least-privilege stance of the whole server (there is no setter to abuse).
    ``total_cost`` is derived, never stored, so it can never drift from its parts.
    """

    name: str
    cpu_cost: float
    ram_cost: float
    pv_cost: float
    gpu_cost: float
    network_cost: float
    load_balancer_cost: float

    @property
    def total_cost(self) -> float:
        return round(
            self.cpu_cost
            + self.ram_cost
            + self.pv_cost
            + self.gpu_cost
            + self.network_cost
            + self.load_balancer_cost,
            2,
        )

    def as_dict(self) -> dict:
        """Serialization intent: a stable, JSON-friendly shape for MCP tool
        results and audit summaries, decoupled from the dataclass field names."""
        return {
            "namespace": self.name,
            "cpuCost": round(self.cpu_cost, 2),
            "ramCost": round(self.ram_cost, 2),
            "pvCost": round(self.pv_cost, 2),
            "gpuCost": round(self.gpu_cost, 2),
            "networkCost": round(self.network_cost, 2),
            "loadBalancerCost": round(self.load_balancer_cost, 2),
            "totalCost": self.total_cost,
            "currency": "USD",
        }


def _normalize(name: str, raw: Dict[str, float]) -> NamespaceCost:
    """Turn a raw per-namespace cost map (OpenCost- or synthetic-shaped) into a
    ``NamespaceCost``. Both backends funnel through here so their output is
    guaranteed identical downstream, the reason the two modes are truly
    interchangeable rather than merely similar."""
    return NamespaceCost(
        name=name,
        cpu_cost=float(raw.get("cpuCost", 0.0) or 0.0),
        ram_cost=float(raw.get("ramCost", 0.0) or 0.0),
        pv_cost=float(raw.get("pvCost", 0.0) or 0.0),
        gpu_cost=float(raw.get("gpuCost", 0.0) or 0.0),
        network_cost=float(raw.get("networkCost", 0.0) or 0.0),
        load_balancer_cost=float(raw.get("loadBalancerCost", 0.0) or 0.0),
    )


class DataSource(ABC):
    """The one abstraction the cost logic depends on.

    WHY AN INTERFACE: it is the seam between "how we get cost numbers" and "what
    we do with them". Because ``CostService`` holds a ``DataSource`` and not a
    concrete backend, the offline demo and the real cluster are the same program
    with a different constructor argument, and a third backend (a billing
    export, a cache) can be added later without touching a line upstream.

    All methods are read-only by design. There is deliberately no write path:
    a cost oracle observes, it never mutates.
    """

    @abstractmethod
    def fetch_costs(self, window: str = "7d") -> Dict[str, NamespaceCost]:
        """Return every namespace's cost for ``window``, keyed by namespace name."""
        raise NotImplementedError


class SyntheticDataSource(DataSource):
    """Offline backend backed by a static JSON file.

    WHY IT EXISTS: reproducibility. The repo must run and its tests must be
    stable with no cluster, no network, and no randomness. The data is loaded
    once from ``synthetic_data.json`` and is fully deterministic, so a test that
    asserts ``payments-api`` costs a given amount will assert the same thing on
    every machine, forever.
    """

    def __init__(self, data_path: Path | str = _SYNTHETIC_DATA_PATH):
        self._data_path = Path(data_path)

    def fetch_costs(self, window: str = "7d") -> Dict[str, NamespaceCost]:
        # window is accepted for interface parity but ignored: the synthetic
        # snapshot represents a fixed 7d window on purpose, to stay deterministic.
        payload = json.loads(self._data_path.read_text(encoding="utf-8"))
        namespaces = payload.get("namespaces", {})
        return {name: _normalize(name, raw) for name, raw in namespaces.items()}


class OpenCostDataSource(DataSource):
    """Real backend: OpenCost's HTTP ``/allocation`` API.

    WHY IT EXISTS: the synthetic mode proves the *shape* of the system; this
    mode proves it against real Kubernetes spend. It calls
    ``GET {base_url}/allocation?window=...&aggregate=namespace`` and normalizes
    the response into the exact same ``NamespaceCost`` objects the synthetic
    source produces.

    OpenCost's response is ``{"code": 200, "data": [ { "<namespace>": {..} } ]}``, where ``data`` is a list whose first element maps namespace name to an allocation
    object carrying ``cpuCost``, ``ramCost``, ``pvCost``, etc.
    """

    def __init__(self, base_url: str, timeout: float = 10.0):
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    def fetch_costs(self, window: str = "7d") -> Dict[str, NamespaceCost]:
        import requests  # lazy: keeps synthetic mode dependency-free

        response = requests.get(
            f"{self._base_url}/allocation",
            params={"window": window, "aggregate": "namespace", "resolution": "1m"},
            timeout=self._timeout,
        )
        response.raise_for_status()
        payload = response.json()

        data = payload.get("data") or []
        if not data:
            return {}
        # data[0] is the allocation set for the requested window.
        allocation_set = data[0] or {}

        costs: Dict[str, NamespaceCost] = {}
        for name, raw in allocation_set.items():
            # OpenCost emits an "__idle__" / "__unallocated__" pseudo-namespace;
            # keep real namespaces only so the tool surface stays clean.
            if name.startswith("__"):
                continue
            costs[name] = _normalize(name, raw)
        return costs


def build_datasource() -> DataSource:
    """Factory selecting the backend from the environment.

    WHY A FACTORY: the choice of backend is a deployment concern, not a code
    concern. Reading ``DATA_SOURCE`` here keeps that decision in one obvious
    place and lets ``server.py`` stay ignorant of how the data arrives.

    Env:
      DATA_SOURCE   "synthetic" (default) | "opencost"
      OPENCOST_URL  base URL for opencost mode (default http://localhost:9003)
    """
    source = os.getenv("DATA_SOURCE", "synthetic").strip().lower()
    if source == "opencost":
        base_url = os.getenv("OPENCOST_URL", "http://localhost:9003")
        return OpenCostDataSource(base_url=base_url)
    if source == "synthetic":
        return SyntheticDataSource()
    raise ValueError(
        f"Unknown DATA_SOURCE={source!r}. Use 'synthetic' or 'opencost'."
    )
