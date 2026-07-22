"""Audit tests, one structured JSON line per recorded event, with all fields."""

from __future__ import annotations

import json

from audit import AuditLog

_REQUIRED_FIELDS = {
    "timestamp",
    "operation",
    "arguments",
    "caller",
    "decision",
    "reason",
    "outcome",
    "result_summary",
}


def test_record_writes_one_json_line(tmp_path):
    log = AuditLog(tmp_path / "audit.log")
    entry = log.record(
        operation="get_cost",
        arguments={"namespace": "ledger"},
        caller="local-stdio",
        decision="allow",
        reason="read-only operation within scope",
        outcome="success",
        result_summary="ledger total=75.4 USD",
    )
    lines = (tmp_path / "audit.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert parsed == entry
    assert _REQUIRED_FIELDS.issubset(parsed)


def test_each_call_appends_exactly_one_line(tmp_path):
    log = AuditLog(tmp_path / "audit.log")
    for i in range(3):
        log.record(
            operation="list_namespaces",
            arguments={},
            caller="local-stdio",
            decision="allow",
            reason="ok",
            outcome="success",
            result_summary=f"call {i}",
        )
    lines = (tmp_path / "audit.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert all(json.loads(line) for line in lines)


def test_denials_are_recorded_too(tmp_path):
    log = AuditLog(tmp_path / "audit.log")
    entry = log.record(
        operation="delete_namespace",
        arguments={"namespace": "ledger"},
        caller="local-stdio",
        decision="deny",
        reason="least-privilege: operation 'delete_namespace' is not allowed",
        outcome="denied",
    )
    assert entry["decision"] == "deny"
    assert entry["result_summary"] is None
