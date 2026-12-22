"""Reconciliation, metrics, payment explanations and the synthetic simulator."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from math import erf, sqrt
from statistics import median

from .engine import APPROVAL_LIMIT, Engine, mask
from .rails import RAILS, TECHNICAL, eta_text

FIRST = ["Anna", "Erik", "Maja", "Lars", "Sofia", "Johan", "Elin", "Karl", "Lena", "Jonas",
         "Hanna", "Felix", "Greta", "Lukas", "Mia", "Jonas", "Laura", "Paul", "Clara", "Max"]
LAST = ["Andersson", "Johansson", "Karlsson", "Nilsson", "Eriksson", "Larsson", "Svensson",
        "Müller", "Schmidt", "Schneider", "Fischer", "Weber", "Wagner", "Becker"]

CHECK_BLOCKS = {"rail_not_available", "no_mandate", "account_not_owned_or_unverified", "payee_name_mismatch",
                "insufficient_settled_cash", "pension_account_locked", "daily_limit_reached"}   # stopped by our own checks before any money moved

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
    "pension_account_locked": "money cannot be withdrawn from a pension account before pension age",
    "daily_limit_reached": "the customer has reached the daily withdrawal limit",
    "direct_debit_disputed": "the customer disputed the direct debit with their bank, so the money was returned",
}
CUSTOMER_TEXT = {   # what the customer sees, in plain words with a next step
    "customer_cancelled": "You cancelled the payment in your bank app. Nothing was charged. You can try again.",
    "timeout": "Your bank did not answer in time. Nothing was charged. Please try again in a minute.",
    "bank_unavailable": "Your bank is not responding right now. Nothing was charged. Try again later or use another method.",
    "wrong_reference": "We received money without your reference, so we are matching it by hand. It will appear within one banking day.",
    "account_closed": "The receiving account is closed. Please add an open account in your name.",
    "insufficient_funds": "There was not enough money in your bank account for the transfer. We will try once more on the next banking day.",
    "mandate_revoked": "Your direct debit approval was cancelled. Set it up again to restart your savings plan.",
    "no_mandate": "Set up a direct debit approval first. It takes about two banking days.",
    "rail_not_available": "This method is not available in your country. Please choose another.",
    "account_not_owned_or_unverified": "We can only pay out to a verified account in your own name. Add and verify one first.",
    "payee_name_mismatch": "The name does not match the account holder. Please check the name on your bank account.",
    "insufficient_settled_cash": "You can withdraw only settled cash. Money from recent sales is usually available after two banking days.",
    "retries_exhausted": "We could not complete the payment. Your money is back in your account and our team has been told.",
    "pension_account_locked": "Money in a pension account can be taken out only from pension age.",
    "daily_limit_reached": "You have reached today's withdrawal limit. You can withdraw again tomorrow.",
}


HOLD_TEXT = {"over_limit": "amount over the limit", "close_name_match": "the name was only a close match",
             "rapid_in_out": "most of a fresh deposit is leaving within 24 hours, a common money-mule pattern",
             "guardian_approval": "this is a child's account, so a guardian must approve",
             "new_bank_account": "the bank account was added less than 7 days ago, a common account-takeover pattern",
             "repeated_failed_attempts": "three or more blocked withdrawal attempts in 24 hours, a sign someone may be probing the account"}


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
            amt = f"{d['amount']:,.0f}" if float(d['amount']).is_integer() else f"{d['amount']:,.2f}"
            txt = f"{'Deposit' if k[0] == 'd' else 'Withdrawal'} of {amt} {d['currency']} via {RAILS[d['rail']].name}."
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
            txt = "Held for a second person's approval (" + HOLD_TEXT[d["reason"]] + ")."
        elif k == "approved":
            txt = f"Approved by {d['by']}."
        elif k == "completed":
            txt = f"Completed; money available at {d['funds_available_at']}."
        elif k == "failed":
            txt = f"Failed because {REASON_TEXT.get(d['reason'], d['reason'])}" + ("; funds returned to the customer." if d["funds_returned"] else ".")
        elif k == "returned":
            txt = f"Returned later because {REASON_TEXT.get(d['reason'], d['reason'])}; ledger and bank lines reversed."
        elif k == "debit_retry_scheduled":
            txt = f"One retry of the direct debit scheduled for {d['on']}."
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
        country = rng.choices(["SE", "NO", "DK", "FI", "DE"], [40, 15, 15, 15, 15])[0]
        name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        acct = f"{country}{rng.randint(10**15, 10**16 - 1)}"
        atype = rng.choices(["standard", "isk", "pension", "child", "company"], [55, 30, 6, 6, 3])[0]
        if country != "SE" and atype == "isk":
            atype = "standard"                  # ISK is a Swedish account type
        c = e.add_customer(name, country, acct, mandate=rng.random() < 0.6, account_type=atype)
        c.variant = "B" if int(c.id[-1], 16) % 2 else "A"
        made.append(c)
    se_in = ["swish"] * 5 + ["paybybank"] * 2 + ["bankgiro_transfer"] * 2 + ["autogiro"]
    se_in_b = ["swish"] * 8 + ["paybybank"] + ["bankgiro_transfer"]      # variant B: Swish shown first
    de_in = ["sepa_instant"] * 4 + ["sepa_ct"] * 3 + ["paybybank"] * 2 + ["sepa_dd"]
    fi_in = ["vipps_mobilepay"] * 4 + ["sepa_instant"] * 3 + ["paybybank"] * 2 + ["sepa_ct"]
    nd_in = ["vipps_mobilepay"] * 6 + ["nordic_transfer"] * 4
    menus = {"SE": se_in, "DE": de_in, "FI": fi_in, "NO": nd_in, "DK": nd_in}
    out_rail = {"SE": ["rix_inst"], "DE": ["sepa_instant", "sepa_ct"], "FI": ["sepa_instant", "sepa_ct"],
                "NO": ["nordic_instant"], "DK": ["nordic_instant"]}
    amounts = {"SEK": [500, 1000, 2500, 5000, 10000, 25000], "NOK": [500, 1000, 2500, 5000, 10000, 25000],
               "DKK": [300, 700, 1500, 3500, 7000, 15000], "EUR": [50, 100, 250, 500, 1000, 2500]}
    for c in made:                                          # monthly savings plans on the 15th
        if c.country in ("SE", "DE") and c.accounts[0].mandate and rng.random() < 0.3:
            e.add_plan(c.id, "autogiro" if c.country == "SE" else "sepa_dd", rng.choice([500, 1000, 2000]) if c.country == "SE" else 100, 15)
    linkers = rng.sample(made, k=max(1, len(made) // 20))   # some customers add a new bank account mid-period
    for day in range(days):
        today = start + timedelta(days=day)
        e.run_plans(today.replace(hour=6))
        e.verify_links(today.replace(hour=7))
        for c in linkers:
            if day == 1:
                c._new_acct = f"{c.country}{rng.randint(10**15, 10**16 - 1)}"
                holder = c.name if rng.random() < 0.85 else "Someone Else"
                e.link_account(c.id, c._new_acct, holder, "autogiro" if c.country == "SE" else "test_payment", today.replace(hour=9))
        for c in made:
            if rng.random() < 0.5:
                at = start + timedelta(days=day, minutes=rng.randint(0, 15 * 60))
                in_test = c.country == "SE"
                menu = se_in_b if (in_test and c.variant == "B") else menus[c.country]
                # synthetic assumption: some visitors leave the deposit page before paying (fewer when the fast option is first)
                abandon = 0.08 if (in_test and c.variant == "B") else 0.12
                if rng.random() < abandon:
                    if in_test:
                        e.experiment.append({"variant": c.variant, "completed": False, "secs": None})
                    continue
                rail = rng.choice(menu)
                if RAILS[rail].needs_mandate and not c.accounts[0].mandate and rng.random() < 0.9:
                    rail = {"SE": "bankgiro_transfer", "DE": "sepa_ct"}[c.country]
                p = e.deposit(c.id, rail, rng.choice(amounts[c.currency]), at)
                if in_test:
                    e.experiment.append({"variant": c.variant, "completed": p.status == "completed", "secs": p.seconds_to_funds})
            if rng.random() < 0.15 and c.settled > 0:
                at = start + timedelta(days=day, hours=rng.randint(8, 22))
                rail = rng.choice(out_rail[c.country])
                acct = c.accounts[0]
                newest = c.accounts[-1]
                if newest.status == "verified" and newest is not acct and rng.random() < 0.6:
                    acct = newest                                     # pays out to the newly linked account
                r = rng.random()
                name, number = c.name, acct.number
                if r < 0.03:
                    number = "SE00UNVERIFIED"                          # someone else's account
                elif r < 0.06:
                    name = name.split()[0] + " Svensson-Berg"          # wrong payee name
                elif r < 0.09:
                    name = name.replace("a", "e", 1)                   # typo: close match
                amount = round(c.settled * rng.choice([0.2, 0.5, 1.0, 1.2]), 2)
                if rng.random() < 0.05 and c.last_deposit_at:
                    at = c.last_deposit_at + timedelta(hours=rng.randint(1, 6))      # fast in-and-out
                    amount = round(min(c.settled, c.last_deposit_amount * 0.95), 2)
                e.withdraw(c.id, rail, amount, number, name, at)
    dd = [p for p in e.payments.values() if p.rail in ("autogiro", "sepa_dd") and p.status == "completed"]
    for p in rng.sample(dd, k=min(len(dd), max(1, len(dd) // 40))):   # a few direct debits are disputed later
        e.return_payment(p.id, "direct_debit_disputed", start + timedelta(days=days))
    return {"customers": len(made), "payments": len(e.payments)}


def experiment(e: Engine) -> dict:
    """A/B test on the Swedish deposit page: B shows Swish first. Two-proportion z-test on completed deposits."""
    arms = {}
    for v in ("A", "B"):
        rows = [r for r in e.experiment if r["variant"] == v]
        done = [r for r in rows if r["completed"]]
        secs = [r["secs"] for r in done if r["secs"] is not None]
        arms[v] = {"visits": len(rows), "completed": len(done),
                   "conversion": round(100 * len(done) / len(rows), 1) if rows else None,
                   "median_time_to_money": human(median(secs)) if secs else None,
                   "share_instant": round(100 * sum(1 for x in secs if x < 60) / len(secs), 1) if secs else None}
    a, b = arms["A"], arms["B"]
    p_value = None
    if a["visits"] and b["visits"]:
        p1, p2 = a["completed"] / a["visits"], b["completed"] / b["visits"]
        pool = (a["completed"] + b["completed"]) / (a["visits"] + b["visits"])
        se = sqrt(pool * (1 - pool) * (1 / a["visits"] + 1 / b["visits"]))
        if se:
            z = (p2 - p1) / se
            p_value = round(2 * (1 - 0.5 * (1 + erf(abs(z) / sqrt(2)))), 4)
    decision = ("Roll out B" if p_value is not None and p_value < 0.05 and b["conversion"] > a["conversion"]
                else "Keep testing" if p_value is not None else "Not enough data")
    base = (a["completed"] / a["visits"]) if a["visits"] else 0.87
    mde = 0.03                                   # smallest lift worth acting on: 3 percentage points
    pbar = base + mde / 2
    n_per_arm = int(((1.96 * sqrt(2 * pbar * (1 - pbar)) + 0.84 * sqrt(base * (1 - base) + (base + mde) * (1 - base - mde))) ** 2) / mde ** 2) + 1
    design = {"primary_metric": "Completed deposits per deposit-page visit",
              "minimum_detectable_effect": "+3 percentage points", "significance": "5% (two-sided)", "power": "80%",
              "sample_needed_per_arm": n_per_arm,
              "sample_so_far_per_arm": min(a["visits"], b["visits"]),
              "progress": round(100 * min(a["visits"], b["visits"]) / n_per_arm, 1),
              "guardrails": ["Deposit failure rate must not rise", "Support contacts per 1,000 visits must not rise",
                             "No drop in deposits by other methods for customers without Swish"],
              "stop_rule": "Decide only when the planned sample is reached; stop early only if a guardrail is breached."}
    if design["sample_so_far_per_arm"] < n_per_arm and decision == "Roll out B":
        decision = "Promising, but wait for the planned sample"
    return {"design": design, "name": "Swish first on the Swedish deposit page", "hypothesis":
            "Showing the fastest method first lifts completed deposits and cuts time to money.",
            "assignment": "by customer ID (stable 50/50 split)", "arms": arms, "p_value": p_value, "decision": decision,
            "note": "Synthetic data with an assumed effect, to show the method, not a real result."}


def health(e: Engine, window: int = 50) -> list[dict]:
    """Per-rail technical success over the most recent attempts, with a simple alert level for the on-call team."""
    by = defaultdict(list)
    for ev in e.audit.events:
        if ev["kind"] == "attempt":
            # rail health counts technical failures only; customer-side outcomes (cancels, closed accounts) are not outages
            by[ev["data"]["rail"]].append(ev["data"]["outcome"] not in ("timeout", "bank_unavailable"))
    out = []
    for rail, xs in sorted(by.items()):
        recent = xs[-window:]
        rate = 100 * sum(recent) / len(recent)
        out.append({"rail": rail, "rail_name": RAILS[rail].name, "recent_attempts": len(recent),
                    "success_rate": round(rate, 1),
                    "status": "ok" if rate >= 97 else "degraded" if rate >= 90 else "alert"})
    return out


# ---------------------------------------------------------------- trends, SLAs, incidents
SLA = {"success_target": 97.0, "instant_seconds": 10}


def trends(e: Engine) -> list[dict]:
    by = defaultdict(lambda: {"payments": 0, "completed": 0, "failed": 0, "volume": defaultdict(float)})
    for p in e.payments.values():
        d = by[p.initiated_at[:10]]
        d["payments"] += 1
        if p.status in ("completed", "returned"):
            d["completed"] += 1
            d["volume"][p.currency] += p.amount if p.direction == "deposit" else -p.amount
        elif p.status == "failed" and p.failure_reason not in CHECK_BLOCKS:
            d["failed"] += 1
    out = []
    for day in sorted(by):
        d = by[day]
        dec = d["completed"] + d["failed"]
        out.append({"day": day, "payments": d["payments"], "success_rate": round(100 * d["completed"] / dec, 1) if dec else None,
                    "net_flow": {k: round(v) for k, v in d["volume"].items()}})
    return out


def sla_report(e: Engine) -> list[dict]:
    rows = []
    for h in health(e, window=10_000):
        rows.append({**h, "target": SLA["success_target"], "breach": h["success_rate"] < SLA["success_target"]})
    return rows


def incidents(e: Engine) -> list[dict]:
    """Turn degraded or failing partners into incidents with drafted updates for internal teams and the partner."""
    out = []
    for h in health(e):
        if h["status"] == "ok":
            continue
        sev = "P1" if h["status"] == "alert" else "P2"
        affected = sum(1 for p in e.payments.values() if p.rail == h["rail"])
        out.append({
            "id": f"inc-{h['rail']}", "rail": h["rail"], "rail_name": h["rail_name"], "severity": sev,
            "success_rate": h["success_rate"], "status": "open",
            "internal_update": (f"{sev}: {h['rail_name']} technical success is {h['success_rate']}% over the last "
                                f"{h['recent_attempts']} attempts (target {SLA['success_target']}%). Retries are running only after "
                                f"both sides confirm a failure, and the fallback route is active where one exists. "
                                f"Customer support: tell customers no money is lost and failed payments are retried or returned. "
                                f"Next update in 60 minutes."),
            "partner_update": (f"Hello, we are seeing elevated timeouts and unavailability on {h['rail_name']} "
                               f"({h['success_rate']}% technical success over our last {h['recent_attempts']} attempts). "
                               f"Can you confirm whether you have an incident open, the expected fix time, and whether any "
                               f"payments are in an unknown state? We will reconcile those against your report."),
            "payments_on_rail": affected,
        })
    return out


# ---------------------------------------------------------------- reconciliation cases
def recon_cases(e: Engine) -> list[dict]:
    store = getattr(e, "_cases", None)
    if store is None:
        store = e._cases = {}
    for b in reconcile(e)["breaks"]:
        cid = "case-" + b["payment_id"].replace(":", "-")
        if cid not in store:
            store[cid] = {"id": cid, **b, "status": "open", "owner": None, "resolution": None,
                          "suggested": {"amount_mismatch": "Check the bank's fee or FX line, then correct the ledger or claim the difference.",
                                        "missing_on_bank_statement": "Wait one banking day; if still missing, ask the partner for the payment trace.",
                                        "missing_in_ledger": "Find the customer from the reference and post the payment, or return it."}[b["type"]]}
    return list(store.values())


def resolve_case(e: Engine, case_id: str, owner: str, resolution: str) -> dict:
    cases = {c["id"]: c for c in recon_cases(e)}
    if case_id not in cases:
        raise KeyError("unknown case")
    if not resolution.strip():
        raise ValueError("a resolution reason is required")
    c = e._cases[case_id]
    c.update(status="resolved", owner=owner, resolution=resolution)
    e.audit.add("recon_case_resolved", c["payment_id"].split(":")[0], datetime(2027, 1, 22, 11), case=case_id, owner=owner)
    return c


# ---------------------------------------------------------------- migration: shadow run, then phased switch
MIGRATION_PHASES = [
    {"phase": 0, "share": 0, "name": "Shadow run", "rule": "New route computed for every withdrawal, no money moves on it"},
    {"phase": 1, "share": 5, "name": "Pilot", "rule": "Go if new-route success is at least the old route's and no reconciliation breaks"},
    {"phase": 2, "share": 25, "name": "Expand", "rule": "Go if support contacts per 1,000 withdrawals do not rise"},
    {"phase": 3, "share": 100, "name": "Full switch", "rule": "Old route kept as the fallback"},
]


def shadow_migration(seed: int = 11, n: int = 2000) -> dict:
    """Move Swedish withdrawals from standard bank transfer (old) to instant (new). Run both routes on the same
    synthetic requests without moving money, compare, then decide whether to start the pilot."""
    from datetime import datetime as _dt
    from random import Random
    rng = Random(seed)
    result = {}
    for code in ("bankgiro_transfer", "rix_inst"):
        rail = RAILS[code]
        ok = fail = 0
        secs = []
        for i in range(n):
            at = _dt(2027, 1, 11, 8) + timedelta(hours=rng.randint(0, 24 * 10))
            outcome = None
            for reason, prob in rail.failure_rates.items():
                if rng.random() < prob:
                    outcome = reason
                    break
            if outcome in TECHNICAL and rail.fallback:
                outcome = None                     # recovered on retry or fallback
            if outcome is None:
                ok += 1
                from .rails import funds_available_at
                secs.append((funds_available_at(rail, at, "SE") - at).total_seconds())
            else:
                fail += 1
        result[code] = {"route": rail.name, "requests": n, "success_rate": round(100 * ok / n, 2),
                        "median_time_to_money": human(median(secs)), "p95_time_to_money": human(sorted(secs)[int(0.95 * len(secs))])}
    old, new = result["bankgiro_transfer"], result["rix_inst"]
    go = new["success_rate"] >= old["success_rate"] - 0.5
    return {"change": "Swedish withdrawals: standard bank transfer → instant transfer (RIX-INST), old route kept as fallback",
            "shadow": [old, new], "phases": MIGRATION_PHASES,
            "decision": ("Go to phase 1 (5% pilot)" if go else "Do not start the pilot: new route is less reliable"),
            "why": (f"New route success {new['success_rate']}% vs old {old['success_rate']}% "
                    f"({'at least as reliable' if new['success_rate'] >= old['success_rate'] else 'within the 0.5 pp tolerance'}); "
                    f"median time to money falls from {old['median_time_to_money']} to {new['median_time_to_money']}.")}


# ---------------------------------------------------------------- ISO 20022 view
def iso20022(e: Engine, payment_id: str) -> dict:
    """The payment as an ISO 20022 customer credit transfer (pain.001-style fields), as banks exchange it."""
    p = e.payments[payment_id]
    c = e.customers[p.customer_id]
    acct = c.accounts[0]
    nordnet = {"name": "Nordic Invest AB (demo)", "account": "SE00DEMO0000000000000001"}
    debtor, creditor = ((c.name, mask(acct.number)), (nordnet["name"], nordnet["account"])) if p.direction == "deposit" \
        else ((nordnet["name"], nordnet["account"]), (c.name, mask(acct.number)))
    return {"message": "pain.001 (customer credit transfer initiation)", "GrpHdr": {"MsgId": p.id, "CreDtTm": p.initiated_at, "NbOfTxs": 1},
            "PmtInf": {"PmtMtd": "TRF", "SvcLvl": "INST" if RAILS[p.rail].instant else "NURG",
                       "Dbtr": {"Nm": debtor[0]}, "DbtrAcct": debtor[1],
                       "CdtTrfTxInf": {"PmtId": {"EndToEndId": p.idempotency_key}, "Amt": {"InstdAmt": p.amount, "Ccy": p.currency},
                                       "Cdtr": {"Nm": creditor[0]}, "CdtrAcct": creditor[1],
                                       "RmtInf": {"Ustrd": f"Nexus Pay {p.direction} {p.id}"}}},
            "note": "Simplified field set for illustration; account numbers masked."}


# ---------------------------------------------------------------- customer view helpers
def deposit_options(e: Engine, customer_id: str, at: datetime, variant_b: bool = True) -> list[dict]:
    c = e.customers[customer_id]
    opts = []
    for r in RAILS.values():
        if c.country in r.countries and "deposit" in r.directions:
            if r.needs_mandate and not any(a.mandate for a in c.accounts):
                continue
            opts.append({"rail": r.code, "name": r.name, "instant": r.instant, "arrives": eta_text(r, at, c.country),
                         "note": r.comparable_to})
    first = {"swish": 0, "vipps_mobilepay": 0, "sepa_instant": 1, "paybybank": 2}
    opts.sort(key=lambda o: (not o["instant"], first.get(o["rail"], 5), o["name"]))   # fastest and most used first
    return opts


def withdrawal_options(e: Engine, customer_id: str, at: datetime) -> dict:
    c = e.customers[customer_id]
    rails = [{"rail": r.code, "name": r.name, "instant": r.instant, "arrives": eta_text(r, at, c.country)}
             for r in RAILS.values() if c.country in r.countries and "withdrawal" in r.directions]
    rails.sort(key=lambda o: not o["instant"])
    return {"available_cash": round(c.settled, 2), "currency": c.currency, "approval_limit": APPROVAL_LIMIT[c.currency],
            "accounts": [{"number": mask(a.number), "ref": a.number[-4:], "holder": a.holder, "status": a.status}
                         for a in c.accounts],
            "methods": rails, "account_type": c.account_type}


def customer_status(e: Engine, payment_id: str) -> dict:
    p = e.payments[payment_id]
    steps = ["Requested", "In progress", "Arrived"]
    stage = {"initiated": 0, "held_for_approval": 1, "completed": 2, "failed": 0, "returned": 0}[p.status]
    if p.status == "held_for_approval":
        msg = "We are making an extra security check. Your money is reserved and you will hear from us within one banking day."
    elif p.status == "completed":
        msg = ("The money is in your account." if p.direction == "deposit" else "The money is on its way to your bank.") + \
              f" Available from {p.funds_available_at.replace('T', ' ')}."
    elif p.status == "returned":
        msg = "This payment was returned by the bank. " + REASON_TEXT.get(p.failure_reason, "")
    else:
        msg = CUSTOMER_TEXT.get(p.failure_reason, "The payment did not go through.")
    return {"payment_id": p.id, "status": p.status, "steps": steps, "stage": stage, "message": msg,
            "amount": p.amount, "currency": p.currency, "method": RAILS[p.rail].name}


# ---------------------------------------------------------------- product view computed from data
def metric_tree(e: Engine) -> dict:
    m = metrics(e)
    inst = [p for p in e.payments.values() if p.status == "completed" and p.direction == "deposit"]
    instant_share = round(100 * sum(1 for p in inst if p.seconds_to_funds < 60) / len(inst), 1) if inst else None
    fails = sum(r["count"] for r in m["failure_reasons"] if r["kind"] == "payment_failure")
    support_per_1000 = round(1000 * fails * 0.4 / max(1, m["payments"]), 1)   # assumption: 40% of failures cause a contact
    returned = sum(1 for p in e.payments.values() if p.status == "returned")
    recon = reconcile(e)
    return {"north_star": {"name": "Money moved successfully", "definition":
                           "Share of deposits and withdrawals sent to a payment rail that complete (our own safety stops excluded)",
                           "value": m["success_rate"]},
            "inputs": [
                {"name": "Payment success rate", "value": f"{m['success_rate']}%", "owner": "Payments team"},
                {"name": "Instant share of deposits", "value": f"{instant_share}%", "owner": "Journeys team"},
                {"name": "Support contacts per 1,000 payments (estimate)", "value": support_per_1000, "owner": "Journeys team"},
                {"name": "Withdrawals held for review", "value": m["safety"]["held_for_approval"], "owner": "Payments team with Risk"},
                {"name": "Returned payments", "value": returned, "owner": "Payments team"},
                {"name": "Reconciliation breaks", "value": recon["break_count"], "owner": "Payments team with Finance"}],
            "guardrails": ["No double payments", "No payout to an account the customer does not own",
                           "Books match the bank every day"]}


def decision_log(e: Engine) -> list[dict]:
    m = metrics(e)
    x = experiment(e)
    rows = {r["rail"] + r["country"] + r["direction"]: r for r in m["by_rail"]}
    def rate(key):
        return rows.get(key, {}).get("success_rate")
    reasons = {r["reason"]: r["count"] for r in m["failure_reasons"]}
    mig = shadow_migration()
    return [
        {"finding": f"Swedish bank-transfer deposits take a median {rows.get('bankgiro_transferSEdeposit', {}).get('median_time_to_funds')} "
                    f"to arrive; Swish takes {rows.get('swishSEdeposit', {}).get('median_time_to_funds')}.",
         "decision": "Test showing Swish first on the Swedish deposit page.",
         "expected": "More completed deposits and more instant money.",
         "result": f"A/B: {x['arms']['A']['conversion']}% → {x['arms']['B']['conversion']}% completed, p = {x['p_value']}. {x['decision']}."},
        {"finding": f"{reasons.get('insufficient_funds', 0)} direct debits failed for lack of money in the customer's bank.",
         "decision": "Retry once on the next banking day and warn the customer the day before collection.",
         "expected": "Fewer failed savings-plan payments without extra bank fees.",
         "result": "Retry live; pre-collection reminder is on the roadmap (Next)."},
        {"finding": f"Instant withdrawals in Sweden succeed {rate('rix_instSEwithdrawal')}% after retries; standard transfers take about two days.",
         "decision": mig["decision"] + ".",
         "expected": "Money reaches customers in seconds with no loss of reliability.",
         "result": mig["why"]},
        {"finding": f"{reasons.get('payee_name_mismatch', 0)} withdrawals stopped on a name mismatch and "
                    f"{m['safety']['held_for_approval']} held for review.",
         "decision": "Keep Verification of Payee strict; show the account holder's name in the app before the customer confirms.",
         "expected": "Fewer stopped withdrawals without weakening fraud controls.",
         "result": "Name preview is on the roadmap (Now)."},
    ]
