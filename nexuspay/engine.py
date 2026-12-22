"""Core engine: customers, safe deposits and withdrawals, confirmed-status retries, ledger, bank statement, audit log.

Everything is synthetic and deterministic for a given seed.
"""
from __future__ import annotations

import hashlib
import json
import random
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from .rails import RAILS, TECHNICAL, funds_available_at, next_banking_day

APPROVAL_LIMIT = {"SEK": 60_000, "EUR": 5_500, "NOK": 60_000, "DKK": 40_000}   # withdrawals above this wait for a second person
MAX_ATTEMPTS = 3
CURRENCY = {"SE": "SEK", "DE": "EUR", "FI": "EUR", "NO": "NOK", "DK": "DKK"}
RAPID_WINDOW = timedelta(hours=24)   # deposit then near-full withdrawal inside this window is reviewed
RAPID_SHARE = 0.8
DAILY_LIMIT = {"SEK": 250_000, "EUR": 25_000, "NOK": 250_000, "DKK": 180_000}   # per customer per day
NEW_ACCOUNT_DAYS = 7                 # withdrawals to a bank account linked this recently get a second look
FAILED_ATTEMPTS_REVIEW = 3          # this many blocked withdrawal attempts in 24 hours sends the next one to review
ACCOUNT_TYPES = ("standard", "isk", "pension", "child", "company")


# ---------------------------------------------------------------- audit log
class AuditLog:
    """Append-only, hash-chained event log: changing any past event breaks the chain."""

    def __init__(self):
        self.events: list[dict] = []

    def add(self, kind: str, payment_id: str | None, at: datetime, **data) -> dict:
        prev = self.events[-1]["hash"] if self.events else "0" * 64
        ev = {"seq": len(self.events) + 1, "kind": kind, "payment_id": payment_id,
              "at": at.isoformat(timespec="seconds"), "data": data, "prev": prev}
        ev["hash"] = hashlib.sha256(json.dumps({k: ev[k] for k in ev if k != "hash"}, sort_keys=True).encode()).hexdigest()
        self.events.append(ev)
        return ev

    def verify(self) -> dict:
        prev = "0" * 64
        for ev in self.events:
            body = {k: ev[k] for k in ev if k != "hash"}
            if ev["prev"] != prev or hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest() != ev["hash"]:
                return {"ok": False, "broken_at": ev["seq"]}
            prev = ev["hash"]
        return {"ok": True, "events": len(self.events)}


# ---------------------------------------------------------------- domain
@dataclass
class Account:
    number: str
    holder: str
    verified: bool = False
    mandate: bool = False
    added_at: datetime | None = None
    status: str = "verified"           # pending / verified / rejected
    method: str = "onboarding"         # how it was verified: autogiro, test_payment, onboarding
    verify_due: datetime | None = None


def mask(number: str) -> str:
    return number[:2] + " •••• " + number[-4:] if len(number) > 6 else "••••"


@dataclass
class Customer:
    id: str
    name: str
    country: str
    accounts: list[Account] = field(default_factory=list)
    settled: float = 0.0       # cash that can be withdrawn
    unsettled: float = 0.0     # cash from recent sales, not yet withdrawable
    last_deposit_at: datetime | None = None
    last_deposit_amount: float = 0.0
    variant: str = "A"         # experiment arm
    account_type: str = "standard"

    @property
    def currency(self):
        return CURRENCY[self.country]


@dataclass
class Payment:
    id: str
    customer_id: str
    direction: str
    rail: str
    amount: float
    currency: str
    initiated_at: str
    status: str = "initiated"
    attempts: int = 0
    failure_reason: str | None = None
    funds_available_at: str | None = None
    seconds_to_funds: float | None = None
    checks: dict = field(default_factory=dict)
    idempotency_key: str = ""


def name_match(given: str, on_file: str) -> str:
    """Verification of Payee style result: match / close_match / no_match."""
    a, b = " ".join(given.lower().split()), " ".join(on_file.lower().split())
    if a == b:
        return "match"
    return "close_match" if SequenceMatcher(None, a, b).ratio() >= 0.8 else "no_match"


class Engine:
    def __init__(self, seed: int = 7):
        self.rng = random.Random(seed)
        self.customers: dict[str, Customer] = {}
        self.payments: dict[str, Payment] = {}
        self.ledger: list[dict] = []        # what our books say
        self.bank: list[dict] = []          # what the bank statement says
        self.audit = AuditLog()
        self.experiment = []                # rows: customer, variant, started, completed
        self.plans: list[dict] = []         # monthly savings plans on direct debit
        self.plan_retries: list[dict] = []  # failed debits waiting for their one retry
        self._posted: set[str] = set()      # idempotency: a payment posts to the ledger once

    # ---------------- helpers
    def _id(self, prefix):
        return f"{prefix}_{uuid.UUID(int=self.rng.getrandbits(128)).hex[:10]}"

    def add_customer(self, name: str, country: str, account_number: str, mandate: bool = False,
                     account_type: str = "standard") -> Customer:
        if account_type not in ACCOUNT_TYPES:
            raise ValueError("unknown account type")
        c = Customer(self._id("cus"), name, country, [Account(account_number, name, verified=True, mandate=mandate)],
                     account_type=account_type)
        self.customers[c.id] = c
        return c

    # ---------------- linking a new bank account
    def link_account(self, customer_id: str, number: str, holder: str, method: str, at: datetime) -> Account:
        """Customer adds a bank account. Autogiro verification takes 2 banking days, a test payment 1.
        The account must be in the customer's own name, or it is rejected."""
        c = self.customers[customer_id]
        if method not in ("autogiro", "test_payment"):
            raise ValueError("method must be autogiro or test_payment")
        if method == "autogiro" and c.country != "SE":
            raise ValueError("Autogiro verification is only for Swedish accounts")
        days = 2 if method == "autogiro" else 1
        due = at
        for _ in range(days):
            due = next_banking_day(due, c.country)
        a = Account(number, holder, verified=False, mandate=(method == "autogiro"), added_at=at,
                    status="pending", method=method, verify_due=due)
        c.accounts.append(a)
        self.audit.add("account_link_requested", None, at, customer=c.id, account=mask(number), method=method,
                       verify_due=due.isoformat(timespec="minutes"))
        return a

    def verify_links(self, now: datetime) -> list[dict]:
        done = []
        for c in self.customers.values():
            for a in c.accounts:
                if a.status == "pending" and a.verify_due and now >= a.verify_due:
                    ok = name_match(a.holder, c.name) != "no_match"
                    a.status, a.verified = ("verified", True) if ok else ("rejected", False)
                    self.audit.add("account_link_" + a.status, None, now, customer=c.id, account=mask(a.number))
                    done.append({"customer": c.id, "account": mask(a.number), "status": a.status})
        return done

    # ---------------- monthly savings plans (direct debit)
    def add_plan(self, customer_id: str, rail: str, amount: float, day: int) -> dict:
        c = self.customers[customer_id]
        if not RAILS[rail].needs_mandate or c.country not in RAILS[rail].countries:
            raise ValueError("savings plans use Autogiro (SE) or SEPA Direct Debit (DE)")
        plan = {"id": self._id("plan"), "customer_id": c.id, "rail": rail, "amount": amount, "day": day, "runs": []}
        self.plans.append(plan)
        return plan

    def run_plans(self, today: datetime) -> list[dict]:
        """Collect plans due today; a debit that fails for lack of money is retried once on the next banking day."""
        out = []
        for r in [r for r in self.plan_retries if r["on"].date() == today.date()]:
            self.plan_retries.remove(r)
            p = self.deposit(r["customer_id"], r["rail"], r["amount"], today)
            r["plan"]["runs"].append({"date": today.date().isoformat(), "payment": p.id, "status": p.status, "retry": True})
            out.append(p)
        for plan in self.plans:
            if today.day == plan["day"]:
                p = self.deposit(plan["customer_id"], plan["rail"], plan["amount"], today)
                plan["runs"].append({"date": today.date().isoformat(), "payment": p.id, "status": p.status, "retry": False})
                if p.failure_reason == "insufficient_funds":
                    c = self.customers[plan["customer_id"]]
                    on = next_banking_day(today, c.country)
                    self.plan_retries.append({**plan, "plan": plan, "on": on})
                    self.audit.add("debit_retry_scheduled", p.id, today, on=on.date().isoformat())
                out.append(p)
        return out

    # ---------------- returns (money that comes back days later)
    def return_payment(self, payment_id: str, reason: str, at: datetime) -> Payment:
        """A completed payment bounces back (e.g. a direct debit the customer disputes, or a closed account).
        We reverse the ledger and the bank line, and take the money back from the customer's cash."""
        p = self.payments[payment_id]
        if p.status != "completed":
            raise ValueError("only completed payments can be returned")
        c = self.customers[p.customer_id]
        sign = -1 if p.direction == "deposit" else 1
        if p.direction == "deposit":
            c.settled -= p.amount
        else:
            c.settled += p.amount
        self.ledger.append({"payment_id": p.id + ":return", "amount": round(sign * p.amount, 2), "currency": p.currency})
        self.bank.append({"payment_id": p.id + ":return", "amount": round(sign * p.amount, 2), "currency": p.currency})
        p.status, p.failure_reason = "returned", reason
        self.audit.add("returned", p.id, at, reason=reason, negative_balance=c.settled < 0)
        return p

    def _attempt(self, rail_code: str) -> str | None:
        for reason, p in RAILS[rail_code].failure_rates.items():
            if self.rng.random() < p:
                return reason
        return None

    def _status_reports(self, outcome: str | None) -> tuple[str, str]:
        """What the payment provider and the bank each report after an attempt. Usually they agree;
        sometimes a timeout hides a payment that actually went through."""
        if outcome is None:
            return "completed", "completed"
        if outcome == "timeout" and self.rng.random() < 0.3:
            return "unknown", "completed"      # money moved, provider timed out: must NOT retry
        return "failed", "failed"

    def _post(self, p: Payment, at: datetime):
        if p.idempotency_key in self._posted:
            self.audit.add("duplicate_blocked", p.id, at, key=p.idempotency_key)
            return
        self._posted.add(p.idempotency_key)
        sign = 1 if p.direction == "deposit" else -1
        self.ledger.append({"payment_id": p.id, "amount": round(sign * p.amount, 2), "currency": p.currency})
        # the bank statement normally agrees; a small share of lines arrive wrong or late (synthetic breaks)
        r = self.rng.random()
        if r < 0.004:
            self.bank.append({"payment_id": p.id, "amount": round(sign * p.amount * 0.99, 2), "currency": p.currency})
        elif r < 0.007:
            pass  # not yet on the statement
        else:
            self.bank.append({"payment_id": p.id, "amount": round(sign * p.amount, 2), "currency": p.currency})

    # ---------------- deposits
    def deposit(self, customer_id: str, rail_code: str, amount: float, at: datetime) -> Payment:
        c, rail = self.customers[customer_id], RAILS[rail_code]
        p = Payment(self._id("pay"), c.id, "deposit", rail_code, round(amount, 2), c.currency, at.isoformat(timespec="seconds"))
        p.idempotency_key = p.id
        self.payments[p.id] = p
        self.audit.add("deposit_initiated", p.id, at, rail=rail_code, amount=p.amount, currency=p.currency)
        if c.country not in rail.countries or "deposit" not in rail.directions:
            return self._fail(p, at, "rail_not_available")
        if rail.needs_mandate and not any(a.mandate for a in c.accounts):
            return self._fail(p, at, "no_mandate")
        return self._run(p, c, rail_code, at)

    # ---------------- withdrawals
    def withdraw(self, customer_id: str, rail_code: str, amount: float, account_number: str,
                 payee_name: str, at: datetime) -> Payment:
        c = self.customers[customer_id]
        p = Payment(self._id("pay"), c.id, "withdrawal", rail_code, round(amount, 2), c.currency, at.isoformat(timespec="seconds"))
        p.idempotency_key = p.id
        self.payments[p.id] = p
        self.audit.add("withdrawal_requested", p.id, at, rail=rail_code, amount=p.amount, currency=p.currency)
        rail = RAILS[rail_code]
        if c.country not in rail.countries or "withdrawal" not in rail.directions:
            return self._fail(p, at, "rail_not_available")

        if c.account_type == "pension":
            return self._fail(p, at, "pension_account_locked")

        acct = next((a for a in c.accounts if a.number == account_number), None)
        p.checks["own_verified_account"] = bool(acct and acct.verified)
        if not p.checks["own_verified_account"]:
            return self._fail(p, at, "account_not_owned_or_unverified")

        vop = name_match(payee_name, acct.holder)
        p.checks["verification_of_payee"] = vop
        self.audit.add("vop_checked", p.id, at, result=vop)
        if vop == "no_match":
            return self._fail(p, at, "payee_name_mismatch")

        p.checks["settled_cash"] = c.settled >= p.amount
        if not p.checks["settled_cash"]:
            return self._fail(p, at, "insufficient_settled_cash")

        today = sum(x.amount for x in self.payments.values()
                    if x.customer_id == c.id and x.direction == "withdrawal" and x.id != p.id
                    and x.status in ("completed", "held_for_approval") and x.initiated_at[:10] == p.initiated_at[:10])
        p.checks["daily_limit_ok"] = today + p.amount <= DAILY_LIMIT[p.currency]
        if not p.checks["daily_limit_ok"]:
            return self._fail(p, at, "daily_limit_reached")

        c.settled -= p.amount                      # reserve funds so they cannot be withdrawn twice
        new_acct = bool(acct.added_at and at - acct.added_at < timedelta(days=NEW_ACCOUNT_DAYS))
        p.checks["new_bank_account"] = new_acct
        recent_fails = sum(1 for x in self.payments.values()
                           if x.customer_id == c.id and x.direction == "withdrawal" and x.status == "failed"
                           and x.failure_reason in ("payee_name_mismatch", "account_not_owned_or_unverified")
                           and at - datetime.fromisoformat(x.initiated_at) < timedelta(hours=24))
        p.checks["repeated_failed_attempts"] = recent_fails >= FAILED_ATTEMPTS_REVIEW
        rapid = bool(c.last_deposit_at and at - c.last_deposit_at < RAPID_WINDOW
                     and p.amount >= RAPID_SHARE * c.last_deposit_amount and p.amount > APPROVAL_LIMIT[p.currency] / 10)
        p.checks["rapid_in_out"] = rapid
        reason = ("over_limit" if p.amount > APPROVAL_LIMIT[p.currency] else
                  "close_name_match" if vop == "close_match" else "rapid_in_out" if rapid else
                  "guardian_approval" if c.account_type == "child" else
                  "new_bank_account" if new_acct else
                  "repeated_failed_attempts" if p.checks["repeated_failed_attempts"] else None)
        if reason:
            p.status = "held_for_approval"
            p.checks["needs_approval"] = True
            self.audit.add("held_for_approval", p.id, at, reason=reason)
            return p
        return self._run(p, c, rail_code, at)

    def approve(self, payment_id: str, approver: str, at: datetime) -> Payment:
        p = self.payments[payment_id]
        if p.status != "held_for_approval":
            raise ValueError("payment is not waiting for approval")
        self.audit.add("approved", p.id, at, by=approver)
        return self._run(p, self.customers[p.customer_id], p.rail, at)

    # ---------------- attempt loop with confirmed-status retries and fallback
    def _run(self, p: Payment, c: Customer, rail_code: str, at: datetime) -> Payment:
        t = at
        while p.attempts < MAX_ATTEMPTS:
            p.attempts += 1
            outcome = self._attempt(rail_code)
            psp, bank = self._status_reports(outcome)
            self.audit.add("attempt", p.id, t, rail=rail_code, n=p.attempts, outcome=outcome or "ok", provider=psp, bank=bank)
            if bank == "completed":
                if psp != "completed":
                    self.audit.add("retry_withheld", p.id, t,
                                   reason="provider timed out but the bank confirms the money moved; no second payment")
                return self._complete(p, c, rail_code, at, t)
            if outcome not in TECHNICAL:
                return self._fail(p, t, outcome, refund=(p.direction == "withdrawal"))
            t += timedelta(seconds=30 * p.attempts)
            self.audit.add("retry_scheduled", p.id, t, reason=outcome)
        fb = RAILS[rail_code].fallback
        if fb:
            self.audit.add("fallback", p.id, t, from_rail=rail_code, to_rail=fb)
            p.rail, p.attempts = fb, 0
            return self._run(p, c, fb, t)
        return self._fail(p, t, "retries_exhausted", refund=(p.direction == "withdrawal"))

    def _complete(self, p: Payment, c: Customer, rail_code: str, start: datetime, t: datetime) -> Payment:
        avail = funds_available_at(RAILS[rail_code], t, c.country)
        p.status, p.rail = "completed", rail_code
        p.funds_available_at = avail.isoformat(timespec="seconds")
        p.seconds_to_funds = (avail - start).total_seconds()
        if p.direction == "deposit":
            c.settled += p.amount
            c.last_deposit_at, c.last_deposit_amount = start, p.amount
        self._post(p, t)
        self.audit.add("completed", p.id, t, funds_available_at=p.funds_available_at)
        return p

    def _fail(self, p: Payment, at: datetime, reason: str, refund: bool = False) -> Payment:
        if refund:
            self.customers[p.customer_id].settled += p.amount
        p.status, p.failure_reason = "failed", reason
        self.audit.add("failed", p.id, at, reason=reason, funds_returned=refund)
        return p

    def to_dict(self, p: Payment) -> dict:
        d = asdict(p)
        d["country"] = self.customers[p.customer_id].country
        return d

    def customer_dict(self, c: Customer) -> dict:
        return {"id": c.id, "name": c.name, "country": c.country, "currency": c.currency,
                "account_type": c.account_type, "settled": round(c.settled, 2), "unsettled": round(c.unsettled, 2),
                "accounts": [{"number": mask(a.number), "ref": a.number[-4:], "holder": a.holder, "status": a.status,
                              "method": a.method, "mandate": a.mandate,
                              "verify_due": a.verify_due.isoformat(timespec="minutes") if a.verify_due else None}
                             for a in c.accounts]}
