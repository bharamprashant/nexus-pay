# Nexus Pay

A deposits and withdrawals simulator for a Nordic investment platform. It shows how money gets into and out of a savings account across Swedish and German payment methods, and how to keep that safe: no payment to the wrong account, no customer paid twice, and books that match the bank every day.

All customers, accounts and payments are synthetic. Scheme timings follow public rules; failure rates are invented for the demo.

## What it covers

| Area | What the code does |
|---|---|
| Payment methods | Swish, pay by bank (open banking), Swedish bank transfer with a 15:00 cut-off, Autogiro direct debit, Swedish instant transfer (RIX-INST), SEPA Instant, SEPA Credit Transfer, SEPA Direct Debit |
| Time to money | Instant methods land in seconds; batch transfers land the next banking day at 12:00, or a day later after the cut-off or at weekends |
| Safe withdrawals | Money goes only to a verified account the customer owns; a Verification of Payee name check (match, close match, no match); only settled cash can leave; funds are reserved while a payment is in flight |
| Second-person approval | Withdrawals over the limit, or with only a close name match, wait for a reviewer |
| Failure handling | Technical failures (timeout, bank down) retry only when both the payment provider and the bank confirm the failure. If the provider times out but the bank says the money moved, there is no retry. After the retries, a fallback route is used. Final failures return reserved funds |
| No double payments | Each payment posts to the ledger once, keyed by payment ID; a second posting is blocked and logged |
| Daily reconciliation | Ledger against bank statement, line by line: amount mismatches, lines missing on the statement, lines missing in the ledger |
| Metrics | Success rate and median time to money per method and country; failure reasons split into rail failures and our own safety checks |
| Audit trail | Every step is an event in a hash-chained log; editing any past event breaks the chain |
| Explanations | A plain-language account of any payment, built only from its logged events, each step citing its event number |

## Run it

```bash
pip install -r requirements-dev.txt
pytest -q                                   # 19 tests
uvicorn nexuspay.app:app --reload           # dashboard at http://localhost:8000, API docs at /docs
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
| GET | `/v1/rails` | Payment methods and their rules |

## Design choices

- **Confirm before retrying.** A timeout does not mean the money did not move. The engine asks both sides and retries only when both say "failed". This is the main protection against paying a customer twice.
- **Reserve, then pay.** Withdrawal funds are reserved at request time and returned on a final failure, so the same cash cannot leave twice.
- **Our checks are not rail failures.** A withdrawal stopped by the payee-name check is the system working. Metrics count it separately so the success rate reflects the rails.
- **Deterministic.** The same seed gives the same simulation, so results can be checked and tests are stable.

## Not in scope yet

Real bank or PSP connections, persistent storage, authentication, ISO 20022 message formats, fraud scoring, and Norwegian, Danish and Finnish methods.

## Author

Prashant Bharam, product owner for payments in regulated fintech. Built as a public portfolio project. MIT licence.
