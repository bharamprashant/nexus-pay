from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from nexuspay import engine as eng
from nexuspay.analytics import experiment, explain, health, metrics, reconcile, simulate
from nexuspay.app import app
from nexuspay.rails import RAILS, funds_available_at

MON_10 = datetime(2027, 1, 11, 10, 0)


def fresh():
    e = eng.Engine(1)
    c = e.add_customer("Anna Karlsson", "SE", "SE111", mandate=True)
    return e, c


def no_failures(monkeypatch):
    monkeypatch.setattr(eng.Engine, "_attempt", lambda self, rail: None)


def test_instant_deposit_completes_in_seconds(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh()
    p = e.deposit(c.id, "swish", 1000, MON_10)
    assert p.status == "completed" and p.seconds_to_funds < 60 and c.settled == 1000


def test_transfer_before_cutoff_lands_next_banking_day_noon():
    at = funds_available_at(RAILS["bankgiro_transfer"], datetime(2027, 1, 15, 14, 0))   # Friday 14:00
    assert at == datetime(2027, 1, 18, 12, 0)                                            # Monday 12:00


def test_transfer_after_cutoff_lands_two_banking_days_later():
    at = funds_available_at(RAILS["bankgiro_transfer"], datetime(2027, 1, 11, 16, 0))   # Monday 16:00
    assert at == datetime(2027, 1, 13, 12, 0)


def test_direct_debit_needs_mandate():
    e = eng.Engine(1)
    c = e.add_customer("Erik Nilsson", "SE", "SE222", mandate=False)
    assert e.deposit(c.id, "autogiro", 500, MON_10).failure_reason == "no_mandate"


def test_rail_must_exist_in_country():
    e, c = fresh()
    assert e.deposit(c.id, "sepa_instant", 100, MON_10).failure_reason == "rail_not_available"


def test_withdrawal_only_to_own_verified_account(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh(); c.settled = 5000
    p = e.withdraw(c.id, "rix_inst", 100, "SE999", "Anna Karlsson", MON_10)
    assert p.failure_reason == "account_not_owned_or_unverified" and c.settled == 5000


def test_verification_of_payee_mismatch_blocks():
    e, c = fresh(); c.settled = 5000
    assert e.withdraw(c.id, "rix_inst", 100, "SE111", "Someone Else", MON_10).failure_reason == "payee_name_mismatch"


def test_close_name_match_is_held_for_approval(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh(); c.settled = 5000
    p = e.withdraw(c.id, "rix_inst", 100, "SE111", "Anna Karlson", MON_10)
    assert p.status == "held_for_approval" and c.settled == 4900          # funds reserved
    assert e.approve(p.id, "reviewer", MON_10).status == "completed"


def test_large_withdrawal_needs_second_person(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh(); c.settled = 100_000
    p = e.withdraw(c.id, "rix_inst", 70_000, "SE111", "Anna Karlsson", MON_10)
    assert p.status == "held_for_approval"


def test_cannot_withdraw_unsettled_cash():
    e, c = fresh(); c.settled, c.unsettled = 100, 10_000
    assert e.withdraw(c.id, "rix_inst", 500, "SE111", "Anna Karlsson", MON_10).failure_reason == "insufficient_settled_cash"


def test_no_retry_when_bank_already_paid(monkeypatch):
    e, c = fresh(); c.settled = 5000
    monkeypatch.setattr(eng.Engine, "_attempt", lambda self, rail: "timeout")
    monkeypatch.setattr(eng.Engine, "_status_reports", lambda self, o: ("unknown", "completed"))
    p = e.withdraw(c.id, "rix_inst", 1000, "SE111", "Anna Karlsson", MON_10)
    assert p.status == "completed" and p.attempts == 1
    assert len([l for l in e.ledger if l["payment_id"] == p.id]) == 1      # paid exactly once
    assert any(ev["kind"] == "retry_withheld" for ev in e.audit.events)


def test_retry_only_after_both_confirm_failure_then_fallback(monkeypatch):
    e, c = fresh(); c.settled = 5000
    calls = {"n": 0}

    def attempt(self, rail):
        calls["n"] += 1
        return "bank_unavailable" if rail == "rix_inst" else None
    monkeypatch.setattr(eng.Engine, "_attempt", attempt)
    p = e.withdraw(c.id, "rix_inst", 1000, "SE111", "Anna Karlsson", MON_10)
    assert p.status == "completed" and p.rail == "bankgiro_transfer"
    assert sum(1 for ev in e.audit.events if ev["kind"] == "retry_scheduled") == eng.MAX_ATTEMPTS
    assert any(ev["kind"] == "fallback" for ev in e.audit.events)


def test_final_failure_returns_reserved_funds(monkeypatch):
    e, c = fresh(); c.settled = 5000
    monkeypatch.setattr(eng.Engine, "_attempt", lambda self, rail: "account_closed")
    p = e.withdraw(c.id, "rix_inst", 1000, "SE111", "Anna Karlsson", MON_10)
    assert p.status == "failed" and c.settled == 5000


def test_ledger_posting_is_idempotent(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh()
    p = e.deposit(c.id, "swish", 100, MON_10)
    e._post(p, MON_10)
    assert len([l for l in e.ledger if l["payment_id"] == p.id]) == 1


def test_reconciliation_finds_breaks():
    e, c = fresh()
    e.ledger += [{"payment_id": "a", "amount": 100, "currency": "SEK"}, {"payment_id": "b", "amount": 50, "currency": "SEK"}]
    e.bank += [{"payment_id": "a", "amount": 99, "currency": "SEK"}, {"payment_id": "c", "amount": 10, "currency": "SEK"}]
    types = sorted(b["type"] for b in reconcile(e)["breaks"])
    assert types == ["amount_mismatch", "missing_in_ledger", "missing_on_bank_statement"]


def test_audit_chain_detects_tampering(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh()
    e.deposit(c.id, "swish", 100, MON_10)
    assert e.audit.verify()["ok"]
    e.audit.events[0]["data"]["amount"] = 1_000_000
    assert not e.audit.verify()["ok"]


def test_explanation_cites_only_logged_events():
    e = eng.Engine(3); simulate(e, 50, 3)
    pid = next(iter(e.payments))
    x = explain(e, pid)
    seqs = {ev["seq"] for ev in e.audit.events if ev["payment_id"] == pid}
    assert x["steps"] and all(s["event"] in seqs for s in x["steps"])


def test_simulation_is_deterministic_and_balanced():
    a, b = eng.Engine(7), eng.Engine(7)
    simulate(a, 100, 5); simulate(b, 100, 5)
    assert metrics(a) == metrics(b)
    assert a.audit.verify()["ok"]
    assert all(c.settled >= 0 for c in a.customers.values())


def test_api_smoke():
    cl = TestClient(app)
    assert cl.post("/v1/reset?customers=50&days=3").status_code == 200
    assert cl.get("/v1/metrics").json()["payments"] > 0
    assert cl.get("/v1/reconciliation").status_code == 200
    assert cl.get("/v1/audit/verify").json()["ok"]
    assert cl.get("/v1/experiments").json()["arms"]
    assert cl.get("/v1/health").status_code == 200
    assert "Nexus Pay" in cl.get("/").text
    assert cl.post("/v1/reset?customers=5000").status_code == 400


def test_rapid_in_and_out_is_held(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh()
    e.deposit(c.id, "swish", 20_000, MON_10)
    p = e.withdraw(c.id, "rix_inst", 19_000, "SE111", "Anna Karlsson", datetime(2027, 1, 11, 13, 0))
    assert p.status == "held_for_approval" and p.checks["rapid_in_out"]


def test_withdrawal_days_later_is_not_flagged(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh()
    e.deposit(c.id, "swish", 20_000, MON_10)
    p = e.withdraw(c.id, "rix_inst", 19_000, "SE111", "Anna Karlsson", datetime(2027, 1, 14, 13, 0))
    assert p.status == "completed"


def test_nordic_markets_use_local_rails(monkeypatch):
    no_failures(monkeypatch)
    e = eng.Engine(2)
    no = e.add_customer("Ola Nordmann", "NO", "NO1")
    assert e.deposit(no.id, "vipps_mobilepay", 1000, MON_10).status == "completed"
    assert e.deposit(no.id, "swish", 1000, MON_10).failure_reason == "rail_not_available"
    fi = e.add_customer("Aino Virtanen", "FI", "FI1")
    assert e.deposit(fi.id, "sepa_instant", 100, MON_10).currency == "EUR"


def test_experiment_reports_both_arms_and_p_value():
    e = eng.Engine(7); simulate(e, 300, 10)
    x = experiment(e)
    assert x["arms"]["A"]["visits"] > 0 and x["arms"]["B"]["visits"] > 0
    assert 0 <= x["p_value"] <= 1 and x["decision"] in ("Roll out B", "Keep testing")


def test_health_flags_a_failing_rail(monkeypatch):
    e, c = fresh(); c.settled = 10**6
    monkeypatch.setattr(eng.Engine, "_attempt", lambda self, rail: "bank_unavailable" if rail == "rix_inst" else None)
    for _ in range(5):
        e.withdraw(c.id, "rix_inst", 100, "SE111", "Anna Karlsson", datetime(2027, 1, 20, 10))
    h = {x["rail"]: x for x in health(e)}
    assert h["rix_inst"]["status"] == "alert" and h["bankgiro_transfer"]["status"] == "ok"
