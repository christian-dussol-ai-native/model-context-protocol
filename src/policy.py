"""policy.py, who may do what.

WHY THIS MODULE EXISTS
----------------------
This module answers authorization questions *before* any cost data is touched.
It is the visible boundary of the thesis this repo argues: security and cost
boundaries belong in auditable infrastructure, not in a prompt you hope holds.

It is kept SEPARATE from ``audit.py`` on purpose. Policy decides *whether* an
action is allowed. Audit records *that* it happened. Two responsibilities, two
files, so the day RBAC or tenant isolation arrives, it lands here and not in a
"governance" grab-bag.

TWO NATURES LIVE HERE, AND THE CODE SAYS SO
--------------------------------------------
Read this module as two things that happen to share a file:

  1. DOMAIN AUTHORIZATION (``DomainPolicy``), legitimately here. Least
     privilege and namespace scoping need *domain vocabulary*: what a namespace
     is, what is in scope. A generic layer above the server does not have that
     vocabulary, so these rules belong in the server. This is the part a future
     engine (Kyverno / OPA / Cedar) would replace, via the ``Policy`` interface.

  2. THE BUDGET GUARD (``BudgetGuard``), deliberately in the WRONG place. A
     budget is cross-instance by nature; an in-memory counter is per-process.
     It sits here for convenience, not correctness, and its docstring says so
     plainly. It marks the boundary where the server stops and the
     infrastructure begins.

DEPENDENCY RULE
---------------
Protocol-agnostic: this module imports NOTHING from ``fastmcp`` and nothing from
``cost_service``/``datasource``. It reasons about abstract tool calls
(``PolicyRequest``), so the exact same policy objects could govern an agent, a
CLI, or a gateway shim, not just this MCP server.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Iterable, Optional

# The complete set of operations this server is allowed to perform. It is an
# ALLOW-LIST, not a block-list: anything not named here is refused by default.
# That is least privilege made concrete, the server can do these three things
# and, by construction, nothing else (no write, no modify, no delete tool can
# even be authorized, because none is on this list).
READ_ONLY_OPERATIONS = frozenset(
    {"get_cost", "list_namespaces", "get_cluster_cost"}
)


@dataclass(frozen=True)
class PolicyRequest:
    """A protocol-agnostic description of an attempted operation.

    WHY NOT PASS THE MCP CALL DIRECTLY: policy must not depend on MCP types, or
    it could never be reused outside this server. So the façade translates each
    tool invocation into this neutral shape, operation name, arguments, and the
    caller's identity if the transport supplied one.
    """

    operation: str
    arguments: dict = field(default_factory=dict)
    caller: str = "anonymous"


@dataclass(frozen=True)
class PolicyDecision:
    """The outcome of a policy check: allowed or not, and why.

    WHY CARRY A REASON EVEN ON ALLOW: the reason is written to the audit trail
    for every decision, allow or deny. An audit line that can only ever say
    "denied" teaches nothing; one that records *why* each call passed or failed
    is what makes the boundary auditable.
    """

    allowed: bool
    reason: str

    @staticmethod
    def allow(reason: str = "authorized") -> "PolicyDecision":
        return PolicyDecision(allowed=True, reason=reason)

    @staticmethod
    def deny(reason: str) -> "PolicyDecision":
        return PolicyDecision(allowed=False, reason=reason)


class Policy(ABC):
    """Interface for DOMAIN authorization decisions.

    WHY AN INTERFACE: today the rules are written in Python. Tomorrow the same
    decision might be delegated to Kyverno, OPA, or Cedar. Encapsulating the
    decision behind this one method means such an engine can replace the
    implementation without ``CostService`` or the MCP façade changing at all.
    The interface is the promise that policy is *swappable*.

    WHY DOMAIN policy specifically lives behind this seam: the questions it
    answers ("is this operation read-only?", "is this namespace in scope?")
    require knowing what the domain's nouns mean. A generic gateway can check a
    token or a rate limit, but it does not know what a ``treasury`` namespace is
    or who is allowed near it. That knowledge belongs to the server, so the
    domain policy belongs to the server.
    """

    @abstractmethod
    def authorize(self, request: PolicyRequest) -> PolicyDecision:
        raise NotImplementedError


class DomainPolicy(Policy):
    """Least privilege + namespace scoping, the rules that need domain vocabulary.

    Two checks, both meant to be obvious to a reader:

      * LEAST PRIVILEGE: the operation must be on the read-only allow-list. Any
        write/modify/delete intent is refused here, explicitly. This is the
        single most important line in the repo to be able to point at and say
        "there, that is where an out-of-scope operation is rejected."

      * NAMESPACE SCOPING: if an allow-list of namespaces is configured, a
        request for anything outside it is refused. Left unset, all namespaces
        are in scope (convenient for the demo); set it to model a tenant that
        may only see its own namespaces.
    """

    def __init__(self, allowed_namespaces: Optional[Iterable[str]] = None):
        # None means "no scoping configured" (all namespaces visible). An empty
        # set would mean "nothing visible", a different, deliberate stance, so
        # the two are kept distinct rather than conflated.
        self._allowed_namespaces = (
            set(allowed_namespaces) if allowed_namespaces is not None else None
        )

    def authorize(self, request: PolicyRequest) -> PolicyDecision:
        # --- LEAST PRIVILEGE -------------------------------------------------
        # The heart of the demonstration. If the operation is not a known
        # read-only operation, it is refused before any data is read. A write
        # tool cannot slip through, because no write tool is on the allow-list.
        if request.operation not in READ_ONLY_OPERATIONS:
            return PolicyDecision.deny(
                f"least-privilege: operation {request.operation!r} is not an "
                f"allowed read-only operation"
            )

        # --- NAMESPACE SCOPING ----------------------------------------------
        if self._allowed_namespaces is not None:
            namespace = request.arguments.get("namespace")
            if namespace is not None and namespace not in self._allowed_namespaces:
                return PolicyDecision.deny(
                    f"namespace {namespace!r} is out of scope for caller "
                    f"{request.caller!r}"
                )

        return PolicyDecision.allow("read-only operation within scope")


class BudgetGuard:
    """A per-process request counter, DELIBERATELY IN THE WRONG PLACE.

    Read this docstring as the argument the repo is making.

    WHAT IT DOES: it counts tool invocations and refuses everything once the
    count exceeds ``BUDGET_LIMIT``. It is a plain in-memory integer.

    WHY IT IS HERE BY CONVENIENCE, NOT BY CORRECTNESS: a budget is a
    CROSS-CUTTING, CROSS-INSTANCE concern. It must be enforced across *all* the
    server processes serving a workload, but this counter lives in the memory
    of ONE process. Behind a load balancer with N instances, each keeps its own
    count, so the effective limit becomes N x BUDGET_LIMIT. The guard does not
    hold horizontally.

    WHY WE DO NOT "FIX" IT: reaching for Redis or a shared state file would hide
    the lesson. The point is not to make an in-memory counter correct; it is to
    show, in code you can run, that this rule does not belong in the server at
    all. A budget belongs to a layer that sees every instance, a gateway. This
    naive counter marks exactly where the server stops and the infrastructure
    begins. See the README's "Known limitation: the budget guard is
    process-local" section: the budget is not badly implemented, it is badly
    PLACED, and that is the whole point.

    It is NOT a ``Policy``: it is intentionally left outside the swappable
    domain-policy interface, because it is not a domain decision. Keeping it out
    of the interface is itself a statement, a future Kyverno/OPA/Cedar engine
    would replace ``DomainPolicy``; it would not, and should not, inherit this.
    """

    def __init__(self, limit: int):
        # limit <= 0 is treated as "no budget enforcement", so the guard can be
        # switched off cleanly for tests or unlimited local exploration.
        self._limit = limit
        self._count = 0  # THE one piece of mutable, stateful data in the server.

    @property
    def count(self) -> int:
        return self._count

    @property
    def limit(self) -> int:
        return self._limit

    def consume(self, request: PolicyRequest) -> PolicyDecision:
        """Count one invocation and decide whether it is within budget.

        Every attempted call consumes a unit, including calls that domain
        policy will later refuse, because a rate guard exists precisely to cap
        *attempts*, not just successes.
        """
        if self._limit <= 0:
            return PolicyDecision.allow("budget enforcement disabled")

        if self._count >= self._limit:
            return PolicyDecision.deny(
                f"budget exhausted: {self._count}/{self._limit} requests used "
                f"(NOTE: this limit is per-process; see README 'Known limitation')"
            )

        self._count += 1
        return PolicyDecision.allow(
            f"within budget: {self._count}/{self._limit} requests used"
        )


def build_budget_guard() -> BudgetGuard:
    """Construct the budget guard from the environment.

    Env:
      BUDGET_LIMIT  max number of tool calls this process will serve
                    (default 100; 0 or negative disables enforcement).
    """
    try:
        limit = int(os.getenv("BUDGET_LIMIT", "100"))
    except ValueError:
        limit = 100
    return BudgetGuard(limit=limit)


def build_domain_policy() -> DomainPolicy:
    """Construct the domain policy from the environment.

    Env:
      ALLOWED_NAMESPACES  optional comma-separated allow-list; unset means all
                          namespaces are in scope (convenient for the demo).
    """
    raw = os.getenv("ALLOWED_NAMESPACES", "").strip()
    if not raw:
        return DomainPolicy(allowed_namespaces=None)
    namespaces = [n.strip() for n in raw.split(",") if n.strip()]
    return DomainPolicy(allowed_namespaces=namespaces)
