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


# ---------------------------------------------------------------- v1.0 features
from datetime import timedelta
from nexuspay.analytics import (customer_status, decision_log, deposit_options, incidents, iso20022, metric_tree,
                                recon_cases, resolve_case, shadow_migration, sla_report, trends)
from nexuspay.rails import is_banking_day


def test_bank_holiday_delays_batch_transfer():
    # Thu 25 Mar 2027 14:00 in Sweden: Good Friday and Easter Monday are bank holidays -> next banking day is Tue 30 Mar
    at = funds_available_at(RAILS["bankgiro_transfer"], datetime(2027, 3, 25, 14, 0), "SE")
    assert at == datetime(2027, 3, 30, 12, 0)
    assert not is_banking_day(datetime(2027, 1, 6), "SE") and is_banking_day(datetime(2027, 1, 6), "DE")


def test_instant_rails_ignore_holidays():
    at = funds_available_at(RAILS["swish"], datetime(2026, 12, 25, 9, 0), "SE")
    assert at - datetime(2026, 12, 25, 9, 0) < timedelta(minutes=1)


def test_pension_account_cannot_withdraw():
    e = eng.Engine(1)
    c = e.add_customer("Karin Berg", "SE", "SE777", account_type="pension"); c.settled = 10_000
    assert e.withdraw(c.id, "rix_inst", 100, "SE777", "Karin Berg", MON_10).failure_reason == "pension_account_locked"
    assert c.settled == 10_000


def test_child_account_needs_guardian(monkeypatch):
    no_failures(monkeypatch)
    e = eng.Engine(1)
    c = e.add_customer("Liam Berg", "SE", "SE778", account_type="child"); c.settled = 10_000
    p = e.withdraw(c.id, "rix_inst", 100, "SE778", "Liam Berg", MON_10)
    assert p.status == "held_for_approval"
    assert [ev for ev in e.audit.events if ev["kind"] == "held_for_approval"][-1]["data"]["reason"] == "guardian_approval"


def test_unknown_account_type_rejected():
    with pytest.raises(ValueError):
        eng.Engine(1).add_customer("X Y", "SE", "SE1", account_type="crypto")


def test_daily_limit(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh(); c.settled = 1_000_000
    for _ in range(4):
        e.withdraw(c.id, "rix_inst", 59_000, "SE111", "Anna Karlsson", MON_10)
    p = e.withdraw(c.id, "rix_inst", 59_000, "SE111", "Anna Karlsson", MON_10)
    assert p.failure_reason == "daily_limit_reached"


def test_account_linking_two_banking_days_then_verified(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh(); c.settled = 5000
    fri = datetime(2027, 1, 15, 10)
    a = e.link_account(c.id, "SE5550000000012345678", "Anna Karlsson", "autogiro", fri)
    assert a.status == "pending" and a.verify_due.date().isoformat() == "2027-01-19"     # Fri -> Mon -> Tue
    assert e.withdraw(c.id, "rix_inst", 100, a.number, "Anna Karlsson", fri).failure_reason == "account_not_owned_or_unverified"
    e.verify_links(datetime(2027, 1, 19, 12))
    assert a.status == "verified"
    p = e.withdraw(c.id, "rix_inst", 100, a.number, "Anna Karlsson", datetime(2027, 1, 19, 13))
    assert p.status == "held_for_approval" and p.checks["new_bank_account"]               # linked < 7 days ago


def test_linking_someone_elses_account_is_rejected():
    e, c = fresh()
    a = e.link_account(c.id, "SE5550000000099999999", "Erik Svensson", "test_payment", MON_10)
    e.verify_links(MON_10 + timedelta(days=3))
    assert a.status == "rejected" and not a.verified


def test_autogiro_linking_only_in_sweden():
    e = eng.Engine(1)
    c = e.add_customer("Max Weber", "DE", "DE1")
    with pytest.raises(ValueError):
        e.link_account(c.id, "DE89370400440532013000", "Max Weber", "autogiro", MON_10)


def test_savings_plan_retries_once_after_insufficient_funds(monkeypatch):
    e, c = fresh()
    calls = {"n": 0}

    def attempt(self, rail):
        calls["n"] += 1
        return "insufficient_funds" if calls["n"] == 1 else None
    monkeypatch.setattr(eng.Engine, "_attempt", attempt)
    plan = e.add_plan(c.id, "autogiro", 1000, 15)
    e.run_plans(datetime(2027, 1, 15, 6))       # Friday: fails
    e.run_plans(datetime(2027, 1, 18, 6))       # Monday: the one retry succeeds
    assert [r["status"] for r in plan["runs"]] == ["failed", "completed"] and plan["runs"][1]["retry"]
    assert c.settled == 1000


def test_savings_plan_needs_direct_debit_rail():
    e, c = fresh()
    with pytest.raises(ValueError):
        e.add_plan(c.id, "swish", 1000, 15)


def test_returned_deposit_reverses_both_sides(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh()
    p = e.deposit(c.id, "autogiro", 1000, MON_10)
    e.return_payment(p.id, "direct_debit_disputed", MON_10 + timedelta(days=3))
    assert p.status == "returned" and c.settled == 0
    assert sum(l["amount"] for l in e.ledger) == 0 and reconcile(e)["break_count"] == 0
    with pytest.raises(ValueError):
        e.return_payment(p.id, "again", MON_10)


def test_recon_case_needs_reason_and_resolves():
    e, c = fresh()
    e.ledger.append({"payment_id": "x1", "amount": 10, "currency": "SEK"})
    cases = recon_cases(e)
    assert cases[0]["status"] == "open" and cases[0]["suggested"]
    with pytest.raises(ValueError):
        resolve_case(e, cases[0]["id"], "ana", " ")
    assert resolve_case(e, cases[0]["id"], "ana", "Posted late, matched")["status"] == "resolved"


def test_shadow_migration_compares_both_routes_and_decides():
    m = shadow_migration()
    assert len(m["shadow"]) == 2 and m["phases"][0]["share"] == 0
    assert m["decision"].startswith(("Go", "Do not"))


def test_incident_drafts_for_failing_partner(monkeypatch):
    e, c = fresh(); c.settled = 10**6
    monkeypatch.setattr(eng.Engine, "_attempt", lambda self, rail: "timeout" if rail == "rix_inst" else None)
    monkeypatch.setattr(eng.Engine, "_status_reports", lambda self, o: ("failed", "failed") if o else ("completed", "completed"))
    for _ in range(5):
        e.withdraw(c.id, "rix_inst", 100, "SE111", "Anna Karlsson", datetime(2027, 1, 20, 10))
    inc = {i["rail"]: i for i in incidents(e)}
    assert inc["rix_inst"]["severity"] == "P1" and "Next update" in inc["rix_inst"]["internal_update"]
    assert any(r["breach"] for r in sla_report(e))


def test_deposit_options_fastest_first_with_eta():
    e, c = fresh()
    opts = deposit_options(e, c.id, datetime(2027, 1, 22, 16))
    assert opts[0]["rail"] == "swish" and opts[0]["instant"]
    slow = [o for o in opts if not o["instant"]]
    assert slow and all("26 Jan" in o["arrives"] for o in slow)      # Fri after cut-off -> Tue


def test_customer_status_messages_are_plain(monkeypatch):
    e, c = fresh()
    monkeypatch.setattr(eng.Engine, "_attempt", lambda self, rail: "customer_cancelled")
    p = e.deposit(c.id, "swish", 100, MON_10)
    s = customer_status(e, p.id)
    assert s["status"] == "failed" and "Nothing was charged" in s["message"]


def test_iso20022_masks_accounts(monkeypatch):
    no_failures(monkeypatch)
    e = eng.Engine(1)
    c = e.add_customer("Anna Karlsson", "SE", "SE4550000000058398257466")
    p = e.deposit(c.id, "swish", 100, MON_10)
    msg = iso20022(e, p.id)
    assert "58398257466" not in str(msg) and msg["PmtInf"]["SvcLvl"] == "INST"


def test_product_views_from_simulation():
    e = eng.Engine(7); simulate(e, 200, 10)
    t = metric_tree(e)
    assert t["north_star"]["value"] and len(t["inputs"]) == 6
    assert len(decision_log(e)) == 4 and trends(e)
    assert e.plans and any(pl["runs"] for pl in e.plans)
    assert all(c.settled >= -1e-9 or any(p.status == "returned" for p in e.payments.values() if p.customer_id == c.id)
               for c in e.customers.values())


def test_api_pages_and_journeys():
    cl = TestClient(app)
    cl.post("/v1/reset?customers=80&days=10")
    for path in ["/", "/app", "/ops", "/product", "/architecture", "/style.css"]:
        r = cl.get(path)
        assert r.status_code == 200 and "{{" not in r.text, path
    for path in ["/v1/trends", "/v1/sla", "/v1/incidents", "/v1/reconciliation/cases", "/v1/migration", "/v1/product"]:
        assert cl.get(path).status_code == 200, path
    cust = cl.get("/v1/customers?country=SE&limit=200").json()
    cid = next(c["id"] for c in cust if c["account_type"] not in ("pension", "child"))
    opts = cl.get(f"/v1/customers/{cid}/deposit-options").json()
    dep = cl.post("/v1/deposits", json={"customer_id": cid, "rail": opts[0]["rail"], "amount": 500}).json()
    assert dep["status"] in ("completed", "failed") and dep["message"]
    w = cl.get(f"/v1/customers/{cid}/withdrawal-options").json()
    wd = cl.post("/v1/withdrawals", json={"customer_id": cid, "rail": w["methods"][0]["rail"], "amount": 10,
                                          "account_ref": w["accounts"][0]["ref"], "payee_name": cl.get(f"/v1/customers/{cid}").json()["name"]}).json()
    assert wd["status"] in ("completed", "held_for_approval", "failed")
    pid = wd["payment_id"]
    assert cl.get(f"/v1/payments/{pid}/iso20022").status_code == 200
    assert cl.get(f"/v1/payments/{pid}/status").json()["steps"]
    link = cl.post("/v1/accounts/link", json={"customer_id": cid, "account_number": "SE4550000000058398257466",
                                              "holder": "Someone Else", "method": "autogiro"})
    assert link.status_code == 200 and link.json()["status"] == "pending"
    assert any(x["status"] == "rejected" for x in cl.post("/v1/accounts/verify-due?days_ahead=5").json())
    assert cl.post("/v1/accounts/link", json={"customer_id": cid, "account_number": "SE45500000", "holder": "A",
                                              "method": "fax"}).status_code == 400
    assert cl.get("/v1/payments/nope/explain").status_code == 404
    assert cl.get("/v1/customers/nope").status_code == 404
    case = cl.get("/v1/reconciliation/cases").json()
    if case:
        r = cl.post(f"/v1/reconciliation/cases/{case[0]['id']}/resolve", json={"owner": "ana", "resolution": "Matched"})
        assert r.status_code == 200 and r.json()["status"] == "resolved"


# ---------------------------------------------------------------- v1.1
def test_repeated_blocked_attempts_send_next_withdrawal_to_review(monkeypatch):
    no_failures(monkeypatch)
    e, c = fresh(); c.settled = 10_000
    for _ in range(3):
        assert e.withdraw(c.id, "rix_inst", 100, "SE111", "Someone Else", MON_10).failure_reason == "payee_name_mismatch"
    p = e.withdraw(c.id, "rix_inst", 100, "SE111", "Anna Karlsson", MON_10 + timedelta(hours=1))
    assert p.status == "held_for_approval" and p.checks["repeated_failed_attempts"]
    later = e.withdraw(c.id, "rix_inst", 100, "SE111", "Anna Karlsson", MON_10 + timedelta(days=2))
    assert later.status == "completed"


def test_experiment_has_design_and_waits_for_sample():
    e = eng.Engine(7); simulate(e, 300, 10)
    x = experiment(e)
    d = x["design"]
    assert d["sample_needed_per_arm"] > 1000 and d["guardrails"] and d["stop_rule"]
    if d["sample_so_far_per_arm"] < d["sample_needed_per_arm"]:
        assert x["decision"] != "Roll out B"


def test_write_rate_limit_and_headers():
    from nexuspay import app as appmod
    appmod.WRITES.clear()
    cl = TestClient(app)
    r = cl.get("/favicon.svg")
    assert r.status_code == 200 and r.headers["x-content-type-options"] == "nosniff"
    codes = [cl.post("/v1/accounts/verify-due?days_ahead=0").status_code for _ in range(appmod.WRITE_LIMIT + 1)]
    assert codes[-1] == 429 and set(codes[:-1]) == {200}
    appmod.WRITES.clear()
