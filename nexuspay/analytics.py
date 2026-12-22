"""Reconciliation, metrics, payment explanations and the synthetic simulator."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from statistics import median

from .engine import Engine
from .rails import RAILS

FIRST = ["Anna", "Erik", "Maja", "Lars", "Sofia", "Johan", "Elin", "Karl", "Lena", "Jonas",
         "Hanna", "Felix", "Greta", "Lukas", "Mia", "Jonas", "Laura", "Paul", "Clara", "Max"]
LAST = ["Andersson", "Johansson", "Karlsson", "Nilsson", "Eriksson", "Larsson", "Svensson",
        "Müller", "Schmidt", "Schneider", "Fischer", "Weber", "Wagner", "Becker"]

CHECK_BLOCKS = {"rail_not_available", "no_mandate", "account_not_owned_or_unverified", "payee_name_mismatch",
                "insufficient_settled_cash"}   # stopped by our own checks before any money moved

REASON_TEXT = {
    "customer_cancelled": "the customer cancelled in their banking app",
    "timeout": "the payment provider did not answer in time",
    "bank_unavailable": "the customer's bank was unavailable",
    "wrong_reference": "the transfer arrived without a usable reference, so it could not be matched to an account",
    "account_closed": "the receiving account is closed",
    "insufficient_funds": "the customer's account did not have enough money for the direct debit",
    "mandate_revoked": "the customer withdrew the direct debit mandate",
    "no_mandate": "there is no signed direct debit mandate",
    "rail_not_available": "this payment method is not offered in the customer's country or direction",
    "account_not_owned_or_unverified": "money may only go to a verified account owned by the customer",
    "payee_name_mismatch": "the name given does not match the account holder (Verification of Payee)",
    "insufficient_settled_cash": "the customer did not have enough settled cash",
    "retries_exhausted": "all retries and the fallback route failed",
}


def reconcile(e: Engine) -> dict:
    """Compare our ledger with the bank statement, line by line."""
    bank = {b["payment_id"]: b for b in e.bank}
    led = {l["payment_id"]: l for l in e.ledger}
    breaks = []
    for pid, l in led.items():
        b = bank.get(pid)
        if b is None:
            breaks.append({"payment_id": pid, "type": "missing_on_bank_statement", "ledger": l["amount"], "bank": None})
        elif abs(b["amount"] - l["amount"]) > 0.005:
            breaks.append({"payment_id": pid, "type": "amount_mismatch", "ledger": l["amount"], "bank": b["amount"]})
    for pid, b in bank.items():
        if pid not in led:
            breaks.append({"payment_id": pid, "type": "missing_in_ledger", "ledger": None, "bank": b["amount"]})
    customer_cash = defaultdict(float)
    for c in e.customers.values():
        customer_cash[c.currency] += c.settled
    return {"ledger_lines": len(led), "bank_lines": len(bank), "matched": len(led) - len(breaks),
            "breaks": breaks, "break_count": len(breaks),
            "customer_cash": {k: round(v, 2) for k, v in customer_cash.items()}}


def metrics(e: Engine) -> dict:
    by = defaultdict(lambda: {"total": 0, "completed": 0, "failed": 0, "held": 0, "blocked": 0, "secs": []})
    reasons = Counter()
    retries_withheld = sum(1 for ev in e.audit.events if ev["kind"] == "retry_withheld")
    duplicates = sum(1 for ev in e.audit.events if ev["kind"] == "duplicate_blocked")
    fallbacks = sum(1 for ev in e.audit.events if ev["kind"] == "fallback")
    for p in e.payments.values():
        country = e.customers[p.customer_id].country
        k = f"{p.direction}|{p.rail}|{country}"
        s = by[k]
        s["total"] += 1
        if p.status == "completed":
            s["completed"] += 1
            s["secs"].append(p.seconds_to_funds)
        elif p.status == "failed" and p.failure_reason in CHECK_BLOCKS:
            s["blocked"] += 1
            reasons[p.failure_reason] += 1
        elif p.status == "failed":
            s["failed"] += 1
            reasons[p.failure_reason] += 1
        elif p.status == "held_for_approval":
            s["held"] += 1
    rows = []
    for k, s in sorted(by.items()):
        direction, rail, country = k.split("|")
        decided = s["completed"] + s["failed"]
        rows.append({"direction": direction, "rail": rail, "rail_name": RAILS[rail].name, "country": country,
                     "payments": s["total"], "success_rate": round(100 * s["completed"] / decided, 1) if decided else None,
                     "held_for_approval": s["held"], "blocked_by_checks": s["blocked"],
                     "median_time_to_funds": human(median(s["secs"])) if s["secs"] else None})
    all_p = list(e.payments.values())
    decided = [p for p in all_p if p.status == "completed" or (p.status == "failed" and p.failure_reason not in CHECK_BLOCKS)]
    ok = sum(1 for p in decided if p.status == "completed")
    return {"payments": len(all_p), "success_rate": round(100 * ok / len(decided), 1) if decided else None,
            "by_rail": rows, "success_rate_note": "Share of payments sent to a payment rail that completed. Payments stopped by our own safety checks are counted separately.",
            "failure_reasons": [{"reason": r, "count": n, "kind": "blocked_by_our_checks" if r in CHECK_BLOCKS else "payment_failure", "meaning": REASON_TEXT.get(r, r)}
                                                 for r, n in reasons.most_common()],
            "safety": {"retries_withheld_to_avoid_double_payment": retries_withheld,
                       "duplicate_postings_blocked": duplicates, "fallback_route_used": fallbacks,
                       "held_for_approval": sum(1 for p in all_p if p.status == "held_for_approval")}}


def human(secs: float) -> str:
    if secs < 120:
        return f"{int(secs)} s"
    if secs < 7200:
        return f"{int(secs // 60)} min"
    return f"{secs / 3600:.1f} h"


def explain(e: Engine, payment_id: str) -> dict:
    """Plain-language account of one payment, built only from its logged events (each step cites an event number)."""
    p = e.payments[payment_id]
    evs = [ev for ev in e.audit.events if ev["payment_id"] == payment_id]
    steps = []
    for ev in evs:
        d, k = ev["data"], ev["kind"]
        if k in ("deposit_initiated", "withdrawal_requested"):
            txt = f"{'Deposit' if k[0] == 'd' else 'Withdrawal'} of {d['amount']} {d['currency']} via {RAILS[d['rail']].name}."
        elif k == "vop_checked":
            txt = f"Verification of Payee returned '{d['result']}'."
        elif k == "attempt":
            txt = (f"Attempt {d['n']} on {RAILS[d['rail']].name}: provider said '{d['provider']}', bank said '{d['bank']}'.")
        elif k == "retry_withheld":
            txt = "No retry: " + d["reason"] + "."
        elif k == "retry_scheduled":
            txt = f"Both sides confirmed a technical failure ({REASON_TEXT[d['reason']]}), so a retry was scheduled."
        elif k == "fallback":
            txt = f"Switched to the fallback route {RAILS[d['to_rail']].name}."
        elif k == "held_for_approval":
            txt = "Held for a second person's approval (" + ("amount over the limit" if d["reason"] == "over_limit" else "the name was only a close match") + ")."
        elif k == "approved":
            txt = f"Approved by {d['by']}."
        elif k == "completed":
            txt = f"Completed; money available at {d['funds_available_at']}."
        elif k == "failed":
            txt = f"Failed because {REASON_TEXT.get(d['reason'], d['reason'])}" + ("; funds returned to the customer." if d["funds_returned"] else ".")
        elif k == "duplicate_blocked":
            txt = "A second ledger posting was blocked (same payment key)."
        else:
            txt = k
        steps.append({"event": ev["seq"], "at": ev["at"], "text": txt})
    nxt = {
        "insufficient_funds": "Ask the customer to top up and retry the debit on the next run.",
        "customer_cancelled": "No action unless it repeats; repeated cancels may mean the flow is confusing.",
        "wrong_reference": "Match manually from the bank statement, then fix the reference instructions in the app.",
        "payee_name_mismatch": "Ask the customer to confirm the account holder's name; never pay out on a mismatch.",
        "account_not_owned_or_unverified": "Ask the customer to link and verify their own account first.",
        "retries_exhausted": "Escalate to the payment partner with the event numbers above.",
    }.get(p.failure_reason, "")
    return {"payment": e.to_dict(p), "steps": steps, "suggested_next_step": nxt,
            "note": "Generated from the event log only; it states nothing that is not in a logged event."}


def simulate(e: Engine, customers: int = 300, days: int = 10, start: datetime | None = None) -> dict:
    start = start or datetime(2027, 1, 11, 8, 0)
    rng = e.rng
    made = []
    for i in range(customers):
        country = "SE" if rng.random() < 0.7 else "DE"
        name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        acct = (f"SE{rng.randint(10**21, 10**22 - 1)}" if country == "SE" else f"DE{rng.randint(10**19, 10**20 - 1)}")
        made.append(e.add_customer(name, country, acct, mandate=rng.random() < 0.6))
    se_in = ["swish"] * 5 + ["paybybank"] * 2 + ["bankgiro_transfer"] * 2 + ["autogiro"]
    de_in = ["sepa_instant"] * 4 + ["sepa_ct"] * 3 + ["paybybank"] * 2 + ["sepa_dd"]
    for day in range(days):
        for c in made:
            if rng.random() < 0.5:
                at = start + timedelta(days=day, minutes=rng.randint(0, 15 * 60))
                rail = rng.choice(se_in if c.country == "SE" else de_in)
                if RAILS[rail].needs_mandate and not c.accounts[0].mandate and rng.random() < 0.9:
                    rail = "bankgiro_transfer" if c.country == "SE" else "sepa_ct"   # most customers without a mandate pick a transfer
                amt = rng.choice([500, 1000, 2500, 5000, 10000, 25000]) if c.country == "SE" else rng.choice([50, 100, 250, 500, 1000, 2500])
                e.deposit(c.id, rail, amt, at)
            if rng.random() < 0.15 and c.settled > 0:
                at = start + timedelta(days=day, hours=rng.randint(8, 22))
                rail = "rix_inst" if c.country == "SE" else rng.choice(["sepa_instant", "sepa_ct"])
                acct = c.accounts[0]
                r = rng.random()
                name, number = c.name, acct.number
                if r < 0.03:
                    number = "SE00UNVERIFIED"                          # someone else's account
                elif r < 0.06:
                    name = name.split()[0] + " Svensson-Berg"          # wrong payee name
                elif r < 0.09:
                    name = name.replace("a", "e", 1)                   # typo: close match
                amount = round(c.settled * rng.choice([0.2, 0.5, 1.0, 1.2]), 2)
                e.withdraw(c.id, rail, amount, number, name, at)
    return {"customers": len(made), "payments": len(e.payments)}
