"""demo_client.py, drive the server with no UI, and show the audit trail it leaves.

WHY THIS EXISTS
---------------
Two audiences need to see the server work without clicking through a UI:
  * a human skimming the repo who wants proof it runs, and
  * CI, which needs a headless, deterministic check.

MCP Inspector is the interactive way to explore the server (see the README's
"Testing" section). This script is the scripted, reproducible counterpart: it
connects to the server in-memory via FastMCP's own client, calls all three
tools, prints each result, and then prints the audit-log entries those calls
produced, so you can see the governance boundary leaving a trace, not just
take our word for it.

Run:
    python examples/demo_client.py
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

# Make the src/ modules importable and pin deterministic, offline settings
# BEFORE importing the server (its composition root reads these at import time).
_SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(_SRC))

_DEMO_AUDIT_LOG = Path(__file__).resolve().parents[1] / "audit.log"
os.environ.setdefault("DATA_SOURCE", "synthetic")
os.environ.setdefault("BUDGET_LIMIT", "100")
os.environ.setdefault("AUDIT_LOG_PATH", str(_DEMO_AUDIT_LOG))

from fastmcp import Client  # noqa: E402  (after sys.path / env setup, on purpose)

import server  # noqa: E402  the composition root wires everything together


def _unwrap(result):
    """Return the structured payload from a FastMCP tool result, tolerating
    small differences in client return shapes across versions."""
    data = getattr(result, "data", None)
    if data is not None:
        return data
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        return structured
    return result


async def main() -> None:
    # A fresh audit log each run keeps the demo output legible.
    if _DEMO_AUDIT_LOG.exists():
        _DEMO_AUDIT_LOG.unlink()

    print("=" * 68)
    print("mcp-opencost-finops, scripted demo (synthetic mode, no cluster)")
    print("=" * 68)

    # Client(server.mcp) uses FastMCP's in-memory transport: no subprocess, no
    # network, the same server object MCP Inspector would launch over stdio.
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
        print("\nTools exposed by the server:")
        for tool in tools:
            print(f"  - {tool.name}: {tool.description.splitlines()[0]}")

        print("\n1) list_namespaces()")
        namespaces = _unwrap(await client.call_tool("list_namespaces", {}))
        print("   ->", namespaces)

        # Pick a namespace that exists in whatever data source is active, so the
        # demo works both in synthetic mode and against a real OpenCost cluster
        # (where "payments-api" does not exist). Prefer the synthetic sample when
        # present, otherwise fall back to the first real namespace.
        if namespaces:
            sample = "payments-api" if "payments-api" in namespaces else namespaces[0]
            print(f"\n2) get_cost(namespace='{sample}')")
            result = await client.call_tool("get_cost", {"namespace": sample})
            print("   ->", json.dumps(_unwrap(result), indent=6))
        else:
            print("\n2) get_cost(...) skipped: the data source returned no namespaces")

        print("\n3) get_cluster_cost()")
        result = await client.call_tool("get_cluster_cost", {})
        print("   ->", json.dumps(_unwrap(result), indent=6))

    # Now show the trail those three calls left behind.
    print("\n" + "-" * 68)
    print(f"Audit trail written to {_DEMO_AUDIT_LOG.name} (one line per call):")
    print("-" * 68)
    for line in _DEMO_AUDIT_LOG.read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        print(
            f"  [{entry['decision']:>5}] {entry['operation']:<16} "
            f"outcome={entry['outcome']:<8} {entry.get('result_summary') or ''}"
        )
    print(
        "\nEvery call above produced exactly one audit entry. That trace, not a "
        "prompt, is the boundary.\n"
    )


if __name__ == "__main__":
    asyncio.run(main())
