"""Product content: problem brief, roadmap, team set-up, compliance register and release notes.
Regulatory dates come from public sources; how each rule applies to a real firm needs Legal's confirmation."""

PRODUCT = {
    "brief": {
        "customer": "Savers and active investors in Sweden, Norway, Denmark, Finland and Germany who move money "
                    "between their bank and their investment account.",
        "problem": "Money in is fast with Swish or Vipps MobilePay but slow by bank transfer; money out often takes a "
                   "banking day or more. When a payment fails, customers rarely know why or what to do. Every failure "
                   "or delay costs trust, a missed trade or a support contact.",
        "evidence": ["Bank-transfer deposits take about 40 hours median in the simulation; instant methods take seconds.",
                     "Most failures are timeouts, cancelled approvals and failed direct debits, each needing a different fix.",
                     "Safety checks stop wrong-account and mule-pattern withdrawals, and must stay strict."],
        "goal": "More money moved successfully and on time, with no loss of safety.",
        "not_doing": ["Card deposits (fees and chargeback risk outweigh the gain for a savings product)",
                      "Crypto on- and off-ramps", "Paying out to third parties"],
    },
    "roadmap": [
        {"when": "Now", "item": "Show the account holder's name before a withdrawal is confirmed",
         "metric": "Fewer name-mismatch stops and support contacts", "team": "Journeys", "tradeoff":
         "Small build; keeps Verification of Payee strict instead of loosening the match."},
        {"when": "Now", "item": "Instant withdrawals in Sweden: 5% pilot after the shadow run",
         "metric": "Median time to money from about 2 days to seconds", "team": "Payments", "tradeoff":
         "Standard transfer stays as the fallback; slower rollout in exchange for no reliability loss."},
        {"when": "Now", "item": "Finish the Swish-first A/B test until it reaches significance",
         "metric": "Completed deposits, instant share", "team": "Journeys", "tradeoff":
         "Waiting costs a few weeks but avoids shipping on noise."},
        {"when": "Next", "item": "Reminder the day before a savings-plan debit",
         "metric": "Fewer failed direct debits", "team": "Journeys", "tradeoff":
         "Adds a message customers may find noisy; test with an opt-out."},
        {"when": "Next", "item": "Euro instant payments and Verification of Payee for Germany and Finland",
         "metric": "Regulatory deadline met; euro time to money", "team": "Payments", "tradeoff":
         "Regulatory work takes capacity from new features; scheduled early to avoid a rushed finish."},
        {"when": "Next", "item": "Autogiro readiness for the new Bankgirot platform",
         "metric": "No savings-plan disruption at cut-over", "team": "Payments", "tradeoff":
         "Shadow run with Bankgirot test files before switching."},
        {"when": "Later", "item": "Pay by bank for Norway and Denmark", "metric": "Instant share in NO and DK",
         "team": "Journeys + Payments", "tradeoff": "Needs a new partner; start partner selection in Next."},
        {"when": "Later", "item": "Smart routing: choose the healthiest partner per payment in real time",
         "metric": "Success rate during partner incidents", "team": "Payments", "tradeoff":
         "More moving parts; only worth it once two partners serve the same rail."},
    ],
    "teams": [
        {"team": "Journeys team", "owns": "Deposit and withdrawal screens, account linking, customer messages, experiments",
         "measures": "Completed deposits, instant share, support contacts"},
        {"team": "Payments team", "owns": "Payment rails and partners, retries and fallback, reconciliation, "
                                         "regulatory changes", "measures": "Success rate, time to money, reconciliation breaks"},
    ],
    "alignment": ["One north-star metric and shared definitions for both teams",
                  "One roadmap with each item tagged to a team and a metric",
                  "Weekly joint priority review; Legal, Compliance and Risk join when an item touches rules",
                  "Changes to customer messages and payment logic ship together behind one release check"],
}

COMPLIANCE = [
    {"rule": "EU Instant Payments Regulation (EU) 2024/886",
     "what": "Payment providers in non-euro member states such as Sweden must be able to receive euro instant transfers "
             "by 9 January 2027, and send them, with Verification of Payee, by 9 July 2027.",
     "product_impact": "Euro instant deposits and withdrawals for German and Finnish customers; payee name check before sending.",
     "owner": "Payments PO with Legal", "status": "Plan in Next; scope for the firm to confirm with Legal"},
    {"rule": "Riksbank expectation on instant payments in SEK",
     "what": "Banks are expected to offer instant SEK payment services, or present a credible plan, by March 2027.",
     "product_impact": "Instant withdrawals in Sweden (pilot in Now).", "owner": "Payments PO", "status": "In progress"},
    {"rule": "Swedish payment infrastructure migration (Bankgirot, ISO 20022)",
     "what": "Account-to-account and Bankgiro payments move to the new ISO 20022-based platform; Autogiro follows later "
             "(preliminary 2028).", "product_impact": "Partner file and message changes; Autogiro savings plans at cut-over.",
     "owner": "Payments PO with Tech", "status": "Readiness in Next"},
    {"rule": "PSD2 (payment services, strong customer authentication)",
     "what": "Payments initiated by the customer need strong authentication; pay by bank uses a licensed initiation service.",
     "product_impact": "BankID or bank login in the deposit flow; no storing of bank credentials.",
     "owner": "Compliance", "status": "Met by design"},
    {"rule": "Anti-money laundering (Swedish AML Act; EU AML Regulation from July 2027)",
     "what": "Monitor money in and out, stop payments to third parties, review unusual patterns.",
     "product_impact": "Own-account-only payouts, mule-pattern and new-account reviews, audit trail.",
     "owner": "Compliance and Risk", "status": "Met by design; thresholds to calibrate with Risk"},
    {"rule": "DORA (digital operational resilience)",
     "what": "Manage ICT third-party risk and major incidents, including payment partners.",
     "product_impact": "Partner health, incident flow, fallback routes, exit options per partner.",
     "owner": "Risk with Payments PO", "status": "Partly met; exit plans per partner on the roadmap"},
    {"rule": "GDPR", "what": "Account numbers and names are personal data: minimise, mask, set retention.",
     "product_impact": "Masked account numbers in every screen and API; retention rules for payment logs.",
     "owner": "Data protection officer", "status": "Masking done; retention to define"},
    {"rule": "Account-type rules (ISK, pension, child accounts)",
     "what": "Pension money cannot be withdrawn before pension age; a guardian approves withdrawals from a child's account.",
     "product_impact": "Withdrawal blocked for pension accounts; guardian approval step for child accounts.",
     "owner": "Legal with Payments PO", "status": "Built"},
]

RELEASES = [
    {"version": "1.1.0", "notes": ["Experiment design: sample size, progress, guardrails and stop rule",
                                   "Review after repeated blocked withdrawal attempts (account probing)",
                                   "Rate limit on write requests; security headers; favicon; 60-second tour"]},
    {"version": "1.0.0", "notes": ["Customer app: deposit, withdraw, link a bank account, payment status",
                                   "Bank-holiday calendars per country; account types (ISK, pension, child, company)",
                                   "Savings plans on direct debit with one retry; returned payments",
                                   "Daily limits and new-bank-account review", "Shadow-run migration with phased switch",
                                   "Partner incidents with drafted updates; reconciliation cases; SLAs; daily trends",
                                   "ISO 20022 view; product pack; architecture page; landing page"]},
    {"version": "0.2.0", "notes": ["Norway, Denmark and Finland", "Money-mule review", "A/B experiment", "Partner health"]},
    {"version": "0.1.0", "notes": ["Sweden and Germany rails", "Safe withdrawals", "Confirmed-status retries",
                                   "Reconciliation", "Metrics dashboard", "Audit trail"]},
]
