# Nexus Pay

[![ci](https://github.com/bharamprashant/nexus-pay/actions/workflows/ci.yml/badge.svg)](https://github.com/bharamprashant/nexus-pay/actions/workflows/ci.yml)

**Live demo:** https://nexus-pay-gwjf.onrender.com (free server: the first load can take about 50 seconds) · API docs at /docs

![Tour of the overview, customer app, operations and product pages](docs/tour.gif)

A deposits and withdrawals simulator for a Nordic investment platform. It shows how money gets into and out of a savings account across Swedish and German payment methods, and how to keep that safe: no payment to the wrong account, no customer paid twice, and books that match the bank every day.

All customers, accounts and payments are synthetic. Scheme timings follow public rules; failure rates are invented for the demo.

## What it covers

| Area | What the code does |
|---|---|
| Markets and methods | Sweden, Norway, Denmark, Finland and Germany. Swish, Vipps MobilePay, pay by bank (open banking), Swedish bank transfer with a 15:00 cut-off, Autogiro direct debit, Swedish instant transfer (RIX-INST), Nordic instant and standard transfers, SEPA Instant, SEPA Credit Transfer, SEPA Direct Debit |
| Time to money | Instant methods land in seconds; batch transfers land the next banking day at 12:00, or a day later after the cut-off or at weekends |
| Safe withdrawals | Money goes only to a verified account the customer owns; a Verification of Payee name check (match, close match, no match); only settled cash can leave; funds are reserved while a payment is in flight |
| Second-person approval | Withdrawals over the limit, with only a close name match, or taking most of a fresh deposit out within 24 hours (a money-mule pattern) wait for a reviewer |
| Failure handling | Technical failures (timeout, bank down) retry only when both the payment provider and the bank confirm the failure. If the provider times out but the bank says the money moved, there is no retry. After the retries, a fallback route is used. Final failures return reserved funds |
| No double payments | Each payment posts to the ledger once, keyed by payment ID; a second posting is blocked and logged |
| Daily reconciliation | Ledger against bank statement, line by line: amount mismatches, lines missing on the statement, lines missing in the ledger |
| Metrics | Success rate and median time to money per method and country; failure reasons split into rail failures and our own safety checks |
| Experiments | A/B test on the Swedish deposit page (Swish shown first): stable 50/50 split by customer ID, planned sample size (3 pp lift, 5% significance, 80% power), guardrails, stop rule, two-proportion z-test and a roll-out decision |
| Partner health | Technical success over each method's last 50 attempts, marked ok, degraded or alert for the on-call team |
| Customer app | Deposit with the fastest method first and the arrival time shown before paying; withdraw to verified own accounts; link a bank account (Autogiro or test payment); plain-language status and failure messages |
| Account types | ISK, pension (no withdrawals), child (guardian approval), company |
| Savings plans | Monthly Autogiro / SEPA Direct Debit with one retry on the next banking day after a failed debit; disputed debits returned and reversed |
| Limits and fraud signals | Daily withdrawal limit; review when the bank account was added in the last 7 days or after repeated blocked attempts |
| Public-demo safety | Rate limit on write requests, security headers, masked account numbers |
| Bank holidays | Per-country calendars for Sweden, Norway, Denmark and euro (TARGET) |
| Migration | Shadow run of Swedish withdrawals on instant vs standard transfer, then phased switch with go/no-go rules |
| Incidents and SLAs | Degraded partners open incidents with drafted internal and partner updates; service levels per method |
| Reconciliation cases | Every break becomes a case with a suggested action, an owner and a required resolution reason |
| Product pack | Problem brief, metric tree, roadmap with trade-offs, two-team set-up, decision log, compliance register, release notes |
| ISO 20022 view | Each payment shown as a simplified pain.001 message with masked accounts |
| Audit trail | Every step is an event in a hash-chained log; editing any past event breaks the chain |
| Explanations | A plain-language account of any payment, built only from its logged events, each step citing its event number |

## Run it

```bash
pip install -r requirements-dev.txt
pytest -q                                   # 47 tests
uvicorn nexuspay.app:app --reload           # http://localhost:8000: overview, /app, /ops, /product, /architecture, API docs at /docs
```

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/reset?seed=7&customers=300&days=10` | New synthetic simulation |
| GET | `/v1/metrics` | Success rate, time to money, failure reasons, safety counters |
| GET | `/v1/reconciliation` | Ledger vs bank statement breaks |
| GET | `/v1/payments?status=held_for_approval` | List payments |
| GET | `/v1/payments/{id}/explain` | Step-by-step explanation from the event log |
| POST | `/v1/withdrawals` | Request a withdrawal |
| POST | `/v1/payments/{id}/approve` | Second-person approval |
| GET | `/v1/audit/verify` | Check the audit chain |
| GET | `/v1/experiments` | A/B test results and decision |
| GET | `/v1/health` | Payment partner health |
| GET | `/v1/rails` | Payment methods and their rules |

## Design choices

- **Confirm before retrying.** A timeout does not mean the money did not move. The engine asks both sides and retries only when both say "failed". This is the main protection against paying a customer twice.
- **Reserve, then pay.** Withdrawal funds are reserved at request time and returned on a final failure, so the same cash cannot leave twice.
- **Our checks are not rail failures.** A withdrawal stopped by the payee-name check is the system working. Metrics count it separately so the success rate reflects the rails.
- **Deterministic.** The same seed gives the same simulation, so results can be checked and tests are stable.

## Not in scope yet

Real bank or provider connections, persistent storage, sign-in, full ISO 20022 schemas, and real experiment data (the A/B effect and failure rates are assumptions, to show the method). Regulatory dates are from public sources; how each rule applies to a real firm needs Legal's confirmation.

## Author

Prashant Bharam, product owner for payments in regulated fintech. Built as a public portfolio project. MIT licence.

Portfolio, case studies and writing: [prashantbharam.com](https://prashantbharam.com) · [LinkedIn](https://www.linkedin.com/in/prashant-bharam)
