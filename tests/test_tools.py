"""Façade tests, the MCP tools, driven in-memory, plus end-to-end governance.

These import ``server`` (the one module that imports fastmcp) and exercise the
tools the way MCP Inspector would, but headless. They prove the wiring: tools
are exposed, return correct data, leave an audit trail, and enforce governance.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import server
from audit import AuditLog
from policy import BudgetGuard, DomainPolicy


def _run(coro):
    """Run an async coroutine from a sync test without a pytest-asyncio plugin."""
    return asyncio.run(coro)


def _unwrap(result):
    data = getattr(result, "data", None)
    if data is not None:
        return data
    return getattr(result, "structured_content", result)


@pytest.fixture
def audit_path(tmp_path, monkeypatch):
    """Point the server's audit log at a temp file and reset governance state so
    tests do not share the process-global budget counter."""
    path = tmp_path / "audit.log"
    monkeypatch.setattr(server, "_audit", AuditLog(path))
    monkeypatch.setattr(server, "_budget_guard", BudgetGuard(limit=100))
    monkeypatch.setattr(server, "_domain_policy", DomainPolicy())
    return path


def _read_audit(path):
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]


def test_three_tools_are_exposed(audit_path):
    from fastmcp import Client

    async def go():
        async with Client(server.mcp) as client:
            return {t.name for t in await client.list_tools()}

    assert _run(go()) == {"list_namespaces", "get_cost", "get_cluster_cost"}


def test_get_cost_returns_structured_breakdown(audit_path):
    from fastmcp import Client

    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool("get_cost", {"namespace": "payments-api"})

    payload = _unwrap(_run(go()))
    assert payload["namespace"] == "payments-api"
    assert payload["totalCost"] == 100.10


def test_each_tool_call_writes_one_audit_entry(audit_path):
    from fastmcp import Client

    async def go():
        async with Client(server.mcp) as client:
            await client.call_tool("list_namespaces", {})
            await client.call_tool("get_cost", {"namespace": "ledger"})
            await client.call_tool("get_cluster_cost", {})

    _run(go())
    entries = _read_audit(audit_path)
    assert len(entries) == 3
    assert [e["operation"] for e in entries] == [
        "list_namespaces",
        "get_cost",
        "get_cluster_cost",
    ]
    assert all(e["decision"] == "allow" and e["outcome"] == "success" for e in entries)


def test_least_privilege_refuses_out_of_scope_operation(audit_path):
    """End-to-end governance: a non-read-only operation is refused before any
    data is touched, and the refusal is audited."""
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError):
        server._governed(
            operation="delete_namespace",
            arguments={"namespace": "ledger"},
            run=lambda: (_ for _ in ()).throw(AssertionError("must not execute")),
        )
    entries = _read_audit(audit_path)
    assert len(entries) == 1
    assert entries[0]["decision"] == "deny"
    assert "least-privilege" in entries[0]["reason"]


def test_budget_guard_blocks_at_the_tool_layer(audit_path, monkeypatch):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    monkeypatch.setattr(server, "_budget_guard", BudgetGuard(limit=1))

    async def go():
        async with Client(server.mcp) as client:
            await client.call_tool("list_namespaces", {})   # 1/1 ok
            with pytest.raises(ToolError):
                await client.call_tool("list_namespaces", {})  # refused

    _run(go())
    entries = _read_audit(audit_path)
    assert entries[-1]["decision"] == "deny"
    assert "budget exhausted" in entries[-1]["reason"]
