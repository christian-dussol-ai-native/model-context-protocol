"""CostService, the business logic of the server, MCP-agnostic.

WHY THIS MODULE EXISTS
----------------------
This is the heart of the reuse story. The real work, "what does this namespace
cost?", "which namespaces exist?", "what is the cluster total?", lives HERE, in
a plain Python class that knows nothing about MCP, nothing about the transport,
nothing about governance. It depends only on the ``DataSource`` abstraction.

The MCP tools in ``server.py`` are a thin FAÇADE over this class. That is a
deliberate design choice, not incidental structure: in later episodes an agent
(and eventually the goose harness) will import ``CostService`` DIRECTLY and use
it without a single MCP decorator in sight. Logic trapped inside ``@mcp.tool``
functions could not be reused that way; logic in a service can.

DEPENDENCY RULE
---------------
``cost_service`` imports ``datasource`` and NOTHING ELSE from the project. It
must never import ``fastmcp``, ``policy``, or ``audit``. Governance decides
*whether* a call is allowed and *records* that it happened; that is the outer
layers' job. This class only knows how to compute costs, which is exactly why
it can be reused under a different governance regime later.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List

from datasource import DataSource, NamespaceCost


class NamespaceNotFound(LookupError):
    """Raised when a caller asks for a namespace that does not exist in the data.

    WHY ITS OWN TYPE: this is a *domain* error (the namespace isn't there), not a
    *governance* refusal (you weren't allowed to ask). Keeping them as distinct
    exception types lets the façade map each to the right response and lets the
    audit log tell "denied by policy" apart from "not found", two very
    different stories for anyone reading the trail.
    """


@dataclass(frozen=True)
class ClusterCost:
    """Aggregate cost across all namespaces, plus the component breakdown.

    WHY KEEP THE BREAKDOWN: a single total answers "how much?"; the breakdown
    answers "on what?", which is the first question any FinOps conversation
    actually reaches for. Providing it here means the agent never has to
    re-aggregate raw data itself.
    """

    total_cost: float
    namespace_count: int
    cpu_cost: float
    ram_cost: float
    pv_cost: float
    gpu_cost: float
    network_cost: float
    load_balancer_cost: float

    def as_dict(self) -> dict:
        return {
            "totalCost": round(self.total_cost, 2),
            "namespaceCount": self.namespace_count,
            "cpuCost": round(self.cpu_cost, 2),
            "ramCost": round(self.ram_cost, 2),
            "pvCost": round(self.pv_cost, 2),
            "gpuCost": round(self.gpu_cost, 2),
            "networkCost": round(self.network_cost, 2),
            "loadBalancerCost": round(self.load_balancer_cost, 2),
            "currency": "USD",
        }


class CostService:
    """Read-only cost queries over a ``DataSource``.

    WHY IT HOLDS NO STATE: every method takes its inputs and returns a fresh
    answer; nothing is remembered between calls. That is not an accident, it is
    what makes the service safe to share across concurrent tool calls and, as the
    README's "Protocol version" note explains, what keeps the whole server
    stateless-friendly ahead of MCP's move to a stateless core. The one stateful
    thing in this codebase (the budget counter) deliberately lives elsewhere.
    """

    def __init__(self, datasource: DataSource, window: str = "7d"):
        # The service is constructed with its backend rather than building one
        # itself: dependency injection keeps it trivially testable (pass a
        # SyntheticDataSource in a fixture) and free of environment lookups.
        self._datasource = datasource
        self._window = window

    def list_namespaces(self) -> List[str]:
        """Return the sorted list of namespaces visible in the cost data.

        Sorted for determinism: the same data yields the same order every time,
        which keeps tool output and tests stable.
        """
        return sorted(self._datasource.fetch_costs(self._window).keys())

    def get_cost(self, namespace: str) -> NamespaceCost:
        """Return the cost breakdown for one namespace.

        Raises ``NamespaceNotFound`` if it does not exist, rather than inventing
        a zero-cost answer, a made-up zero would silently hide typos and missing
        data, the opposite of what a cost tool owes its caller.
        """
        costs = self._datasource.fetch_costs(self._window)
        if namespace not in costs:
            raise NamespaceNotFound(namespace)
        return costs[namespace]

    def get_cluster_cost(self) -> ClusterCost:
        """Return the cluster-wide total and its per-resource breakdown.

        Computed by summing the same normalized readings the per-namespace tool
        returns, so the parts always reconcile with the whole.
        """
        costs: Dict[str, NamespaceCost] = self._datasource.fetch_costs(self._window)
        agg = {
            "cpu": 0.0,
            "ram": 0.0,
            "pv": 0.0,
            "gpu": 0.0,
            "network": 0.0,
            "lb": 0.0,
        }
        for c in costs.values():
            agg["cpu"] += c.cpu_cost
            agg["ram"] += c.ram_cost
            agg["pv"] += c.pv_cost
            agg["gpu"] += c.gpu_cost
            agg["network"] += c.network_cost
            agg["lb"] += c.load_balancer_cost

        total = sum(agg.values())
        return ClusterCost(
            total_cost=round(total, 2),
            namespace_count=len(costs),
            cpu_cost=round(agg["cpu"], 2),
            ram_cost=round(agg["ram"], 2),
            pv_cost=round(agg["pv"], 2),
            gpu_cost=round(agg["gpu"], 2),
            network_cost=round(agg["network"], 2),
            load_balancer_cost=round(agg["lb"], 2),
        )
