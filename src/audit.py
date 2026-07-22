"""audit.py, what happened.

WHY THIS MODULE EXISTS
----------------------
Separate from ``policy.py`` on purpose. Policy decides *whether* a call is
allowed; audit records *that* the call was made and how it resolved. The thesis
of the repo is that boundaries must live in infrastructure you can AUDIT, this
module is the "audit" half of that sentence made real. Every tool call, allowed
or denied, leaves exactly one durable, structured trace.

WHY JSON LINES TO A FILE (AND NOT STDOUT)
-----------------------------------------
Two reasons, one hard and one soft:

  * HARD: MCP's stdio transport reserves stdout exclusively for JSON-RPC
    messages. Anything else written there corrupts the protocol stream. So the
    audit trail MUST go to a file (or a non-stdout sink), never to print().

  * SOFT: JSON Lines (one JSON object per line) is append-only, greppable, and
    trivially ingested by log pipelines. It is a minimal, honest audit brick,
    and the README notes that the protocol's own direction points beyond it,
    toward OpenTelemetry.

SECURITY
--------
This logger records operation names, arguments (namespace names only, here),
caller identity, the policy decision, and a short result summary. It must never
be handed secrets to log, and by construction it is not, because the tool
arguments in this server carry no credentials.

DEPENDENCY RULE
---------------
Protocol-agnostic: no ``fastmcp`` import, no dependency on the cost logic. It
takes primitive values and writes them, so any caller, server, agent, or
harness, can reuse it unchanged.
"""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


class AuditLog:
    """Append-only JSON-lines audit sink.

    WHY A LOCK: tool calls may arrive concurrently; a mutex around the append
    keeps individual JSON lines from interleaving into corruption. The audit
    trail is only useful if every line is complete and parseable.
    """

    def __init__(self, path: Path | str = "audit.log"):
        self._path = Path(path)
        self._lock = threading.Lock()
        # Ensure the parent directory exists so the first write never fails
        # silently and loses the very first audited event.
        if self._path.parent and not self._path.parent.exists():
            self._path.parent.mkdir(parents=True, exist_ok=True)

    def record(
        self,
        *,
        operation: str,
        arguments: dict,
        caller: str,
        decision: str,
        reason: str,
        outcome: str,
        result_summary: Optional[str] = None,
    ) -> dict:
        """Write exactly one audit entry and return it.

        WHY RETURN THE ENTRY: tests and the demo client assert on what was
        logged; returning the same dict that was written lets them inspect it
        without re-reading the file, and guarantees they see precisely what the
        trail recorded.

        Fields:
          timestamp       UTC ISO-8601, when the call resolved
          operation       the tool name
          arguments        the (secret-free) call arguments
          caller           identity if the transport supplied one, else default
          decision         "allow" | "deny"  (the governance outcome)
          reason           why policy allowed or denied
          outcome          "success" | "denied" | "error"
          result_summary   short human-readable result (never the full payload)
        """
        entry = {
            # datetime.now(timezone.utc) is the real wall clock; this is ordinary
            # runtime code, so it is available and appropriate here.
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "operation": operation,
            "arguments": arguments,
            "caller": caller,
            "decision": decision,
            "reason": reason,
            "outcome": outcome,
            "result_summary": result_summary,
        }
        line = json.dumps(entry, ensure_ascii=False)
        with self._lock:
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return entry


def diagnostic(message: str) -> None:
    """Write a human-facing diagnostic line to STDERR (never stdout).

    WHY IT EXISTS: during stdio transport, stdout belongs to JSON-RPC. Any
    operational message a developer wants to see at the console must go to
    stderr instead. This tiny helper keeps that rule in one place so no stray
    print() ever corrupts the protocol stream.
    """
    print(message, file=sys.stderr, flush=True)


def build_audit_log() -> AuditLog:
    """Construct the audit log from the environment.

    Env:
      AUDIT_LOG_PATH  file to append JSON-lines audit entries to
                      (default "audit.log").
    """
    return AuditLog(path=os.getenv("AUDIT_LOG_PATH", "audit.log"))
