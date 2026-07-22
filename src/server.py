"""server.py, the MCP façade.

WHY THIS MODULE EXISTS
----------------------
This is the ONLY file that knows MCP exists. It is the protocol boundary and
nothing more. Its job is to expose ``CostService`` over MCP as three read-only
tools, wrapping each call in governance (policy + budget + audit).

Every tool function here is deliberately THIN. It does not compute costs. It:
  1. describes the attempted call as a protocol-agnostic PolicyRequest,
  2. runs the budget guard and the domain policy,
  3. delegates the real work to CostService,
  4. records exactly one audit entry,
  5. returns the result, or raises a clean MCP error if refused.

All of that lives in one helper, ``_governed``, so the governance flow is
visible in a single place and each tool reads as one line of intent.

DEPENDENCY RULE (the invariant)
-------------------------------
This is the ONLY module in ``src/`` allowed to import ``fastmcp``. Run
``grep -rn "fastmcp" src/`` and you should see hits in this file and nowhere
else. That one-way flow (server -> policy/audit -> cost_service -> datasource)
is what lets an agent or another harness reuse ``CostService`` unchanged.
"""

from __future__ import annotations

import os

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

# Inner layers, none of these know MCP exists.
from audit import build_audit_log, diagnostic
from cost_service import CostService, NamespaceNotFound
from datasource import build_datasource
from policy import (
    PolicyRequest,
    build_budget_guard,
    build_domain_policy,
)

# --- Composition root --------------------------------------------------------
# The one place the layers are wired together. Each component is built from the
# environment (DATA_SOURCE, BUDGET_LIMIT, ALLOWED_NAMESPACES, AUDIT_LOG_PATH) and
# handed to the next. This is the only spot that knows the concrete wiring; the
# tools below stay ignorant of it.
mcp = FastMCP("mcp-opencost-finops")

_datasource = build_datasource()
_cost_service = CostService(_datasource)
_domain_policy = build_domain_policy()
_budget_guard = build_budget_guard()
_audit = build_audit_log()


def _caller() -> str:
    """Identify the caller.

    WHY THIS IS A STUB TODAY: over stdio there is no authenticated identity:
    the caller is simply the local process that launched the server. In a remote
    MCP deployment this is where the OAuth token subject (resource-scoped) would
    be read. Keeping it a named function marks the seam where real identity plugs
    in, without pretending we have it now.
    """
    return os.getenv("MCP_CALLER", "local-stdio")


def _governed(operation: str, arguments: dict, run):
    """Run one tool call under governance: budget -> policy -> execute -> audit.

    This helper IS the governed-request flow from ARCHITECTURE.md, in code. Read
    top to bottom, it is the whole thesis of the repo:

      * the budget guard caps how many calls this process will serve,
      * the domain policy enforces least privilege and namespace scope,
      * a refusal is recorded and returned as a clean MCP error, the call never
        reaches the data,
      * an allowed call is executed and its result summarized into the audit
        trail.

    Exactly one audit entry is written per invocation, whatever the outcome.
    """
    request = PolicyRequest(operation=operation, arguments=arguments, caller=_caller())

    # 1. BUDGET GUARD (cross-cutting, deliberately process-local, see policy.py).
    #    Every attempt consumes a unit, including one policy will later refuse.
    budget = _budget_guard.consume(request)
    if not budget.allowed:
        _audit.record(
            operation=operation,
            arguments=arguments,
            caller=request.caller,
            decision="deny",
            reason=budget.reason,
            outcome="denied",
        )
        raise ToolError(f"request refused: {budget.reason}")

    # 2. DOMAIN POLICY (least privilege + namespace scope).
    decision = _domain_policy.authorize(request)
    if not decision.allowed:
        _audit.record(
            operation=operation,
            arguments=arguments,
            caller=request.caller,
            decision="deny",
            reason=decision.reason,
            outcome="denied",
        )
        raise ToolError(f"request refused: {decision.reason}")

    # 3. EXECUTE the real business logic (CostService, MCP-unaware).
    try:
        result, summary = run()
    except NamespaceNotFound as exc:
        # A domain error, not a governance refusal: the call was allowed, the
        # namespace simply does not exist. The audit line says so distinctly.
        _audit.record(
            operation=operation,
            arguments=arguments,
            caller=request.caller,
            decision="allow",
            reason=decision.reason,
            outcome="error",
            result_summary=f"namespace not found: {exc}",
        )
        raise ToolError(f"namespace not found: {exc}")

    # 4. AUDIT the successful, authorized call.
    _audit.record(
        operation=operation,
        arguments=arguments,
        caller=request.caller,
        decision="allow",
        reason=decision.reason,
        outcome="success",
        result_summary=summary,
    )
    return result


# --- Tools (the thin façade) -------------------------------------------------
# Each tool is read-only by design. There is intentionally no create/update/
# delete tool anywhere in this file, least privilege starts with what is never
# exposed, and is enforced again by DomainPolicy's allow-list at call time.

# MCP tool annotations. These tools only ever READ. Declaring the hints at the
# protocol level means any MCP host (and MCP Inspector) shows them as read-only
# and non-destructive, so least privilege is visible in the tool metadata
# itself, not only enforced in policy.py at call time. Without these, MCP's
# defaults would advertise the opposite (not read-only, destructive).
READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,      # the tool only ever reads, never mutates
    "destructiveHint": False,  # nothing it does can be destructive
    "idempotentHint": True,    # same call, same reading, no side effects
    "openWorldHint": False,    # bounded to this cluster's cost data
}


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def list_namespaces() -> list[str]:
    """List the Kubernetes namespaces that have cost data.

    WHY START HERE: it is the agent's entry point, you cannot ask what a
    namespace costs before you know which namespaces exist. Read-only.
    """
    return _governed(
        operation="list_namespaces",
        arguments={},
        run=lambda: (
            (ns := _cost_service.list_namespaces()),
            f"{len(ns)} namespaces",
        ),
    )


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def get_cost(namespace: str) -> dict:
    """Return the cost breakdown for a single namespace.

    Args:
        namespace: the Kubernetes namespace to price (e.g. "payments-api").

    WHY IT RETURNS A BREAKDOWN, NOT JUST A TOTAL: the per-resource split (cpu,
    ram, storage, gpu, network, load balancer) is what turns a number into a
    FinOps decision. Read-only; refuses namespaces outside the caller's scope.
    """
    return _governed(
        operation="get_cost",
        arguments={"namespace": namespace},
        run=lambda: (
            (cost := _cost_service.get_cost(namespace)).as_dict(),
            f"{namespace} total={cost.total_cost} USD",
        ),
    )


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
def get_cluster_cost() -> dict:
    """Return the cluster-wide total cost and its per-resource breakdown.

    WHY IT EXISTS: the single question every cost review opens with, "what are
    we spending in total, and on what?", answered without the agent having to
    fetch and re-aggregate every namespace itself. Read-only.
    """
    return _governed(
        operation="get_cluster_cost",
        arguments={},
        run=lambda: (
            (cc := _cost_service.get_cluster_cost()).as_dict(),
            f"cluster total={cc.total_cost} USD across {cc.namespace_count} namespaces",
        ),
    )


if __name__ == "__main__":
    # stdio transport is the default and the simplest for local use: the MCP
    # host (e.g. MCP Inspector) launches this file and speaks JSON-RPC over
    # stdin/stdout. Diagnostics go to stderr so they never corrupt that stream.
    diagnostic(
        f"[mcp-opencost-finops] starting | DATA_SOURCE="
        f"{os.getenv('DATA_SOURCE', 'synthetic')} | "
        f"BUDGET_LIMIT={_budget_guard.limit} | "
        f"AUDIT_LOG_PATH={os.getenv('AUDIT_LOG_PATH', 'audit.log')}"
    )
    mcp.run()
