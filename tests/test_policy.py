"""Policy tests, least privilege, namespace scoping, and the budget guard.

These are the pedagogical core of the repo: the refusal is a passing test, not
a comment.
"""

from __future__ import annotations

from policy import BudgetGuard, DomainPolicy, PolicyRequest


# --- Least privilege ---------------------------------------------------------


def test_read_only_operation_is_allowed():
    d = DomainPolicy().authorize(PolicyRequest("get_cost", {"namespace": "ledger"}))
    assert d.allowed


def test_unknown_operation_is_refused_by_least_privilege():
    d = DomainPolicy().authorize(PolicyRequest("delete_namespace", {"namespace": "ledger"}))
    assert not d.allowed
    assert "least-privilege" in d.reason


def test_write_intent_is_refused():
    # Anything not on the read-only allow-list is refused, by construction.
    for op in ("write_cost", "update_budget", "patch_namespace", "exec"):
        d = DomainPolicy().authorize(PolicyRequest(op, {}))
        assert not d.allowed


# --- Namespace scoping -------------------------------------------------------


def test_in_scope_namespace_allowed():
    policy = DomainPolicy(allowed_namespaces=["payments-api", "ledger"])
    d = policy.authorize(PolicyRequest("get_cost", {"namespace": "payments-api"}))
    assert d.allowed


def test_out_of_scope_namespace_refused():
    policy = DomainPolicy(allowed_namespaces=["payments-api"])
    d = policy.authorize(PolicyRequest("get_cost", {"namespace": "treasury"}))
    assert not d.allowed
    assert "out of scope" in d.reason


def test_scoping_ignores_argumentless_operations():
    # list_namespaces / get_cluster_cost carry no namespace; scoping must not
    # accidentally block them.
    policy = DomainPolicy(allowed_namespaces=["payments-api"])
    assert policy.authorize(PolicyRequest("list_namespaces", {})).allowed
    assert policy.authorize(PolicyRequest("get_cluster_cost", {})).allowed


# --- Budget guard ------------------------------------------------------------


def test_budget_guard_blocks_over_the_limit():
    guard = BudgetGuard(limit=2)
    req = PolicyRequest("get_cost", {"namespace": "ledger"})
    assert guard.consume(req).allowed          # 1/2
    assert guard.consume(req).allowed          # 2/2
    third = guard.consume(req)                 # 3rd refused
    assert not third.allowed
    assert "budget exhausted" in third.reason
    assert guard.count == 2                     # refused calls do not increment


def test_budget_guard_can_be_disabled():
    guard = BudgetGuard(limit=0)
    for _ in range(5):
        assert guard.consume(PolicyRequest("get_cost", {})).allowed


def test_budget_guard_counts_every_attempt():
    guard = BudgetGuard(limit=10)
    guard.consume(PolicyRequest("list_namespaces", {}))
    guard.consume(PolicyRequest("get_cluster_cost", {}))
    assert guard.count == 2
