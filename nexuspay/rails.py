"""Payment methods (rails) and their behaviour. Timings follow public scheme rules; failure rates are synthetic."""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, time

CUTOFF = time(15, 0)          # standard bank-transfer cut-off (synthetic, typical Swedish value)
CREDIT_TIME = time(12, 0)     # next-banking-day credit time for batch transfers


@dataclass(frozen=True)
class Rail:
    code: str
    name: str
    countries: tuple
    directions: tuple          # "deposit", "withdrawal"
    instant: bool
    comparable_to: str         # plain-language note for readers
    failure_rates: dict = field(default_factory=dict)  # reason -> probability per attempt
    needs_mandate: bool = False
    fallback: str | None = None


RAILS = {
    "swish": Rail("swish", "Swish", ("SE",), ("deposit",), True, "Sweden's mobile instant payment",
                  {"customer_cancelled": 0.02, "timeout": 0.01}),
    "paybybank": Rail("paybybank", "Pay by bank (open banking)", ("SE", "DE", "FI"), ("deposit",), True,
                      "customer logs in to their bank and approves", {"customer_cancelled": 0.04, "bank_unavailable": 0.01}),
    "bankgiro_transfer": Rail("bankgiro_transfer", "Bank transfer (SE)", ("SE",), ("deposit", "withdrawal"), False,
                              "standard Swedish account transfer with cut-off", {"wrong_reference": 0.01, "account_closed": 0.003}),
    "rix_inst": Rail("rix_inst", "Instant transfer (SE, RIX-INST)", ("SE",), ("withdrawal",), True,
                     "Swedish instant credit transfer", {"timeout": 0.05, "bank_unavailable": 0.03, "account_closed": 0.003},
                     fallback="bankgiro_transfer"),
    "autogiro": Rail("autogiro", "Autogiro (direct debit)", ("SE",), ("deposit",), False,
                     "Swedish direct debit on a signed mandate", {"insufficient_funds": 0.03, "mandate_revoked": 0.005},
                     needs_mandate=True),
    "vipps_mobilepay": Rail("vipps_mobilepay", "Vipps MobilePay", ("NO", "DK", "FI"), ("deposit",), True,
                            "Nordic mobile instant payment (like Swish)", {"customer_cancelled": 0.03, "timeout": 0.01}),
    "nordic_instant": Rail("nordic_instant", "Instant transfer (NO/DK)", ("NO", "DK"), ("withdrawal",), True,
                           "domestic instant credit transfer", {"timeout": 0.04, "bank_unavailable": 0.02, "account_closed": 0.003},
                           fallback="nordic_transfer"),
    "nordic_transfer": Rail("nordic_transfer", "Bank transfer (NO/DK)", ("NO", "DK"), ("deposit", "withdrawal"), False,
                            "standard domestic transfer with cut-off", {"wrong_reference": 0.01, "account_closed": 0.003}),
    "sepa_instant": Rail("sepa_instant", "SEPA Instant", ("DE", "FI"), ("deposit", "withdrawal"), True,
                         "euro instant transfer, under 10 seconds, 24/7", {"timeout": 0.05, "bank_unavailable": 0.03, "account_closed": 0.003},
                         fallback="sepa_ct"),
    "sepa_ct": Rail("sepa_ct", "SEPA Credit Transfer", ("DE", "FI"), ("deposit", "withdrawal"), False,
                    "standard euro transfer, next banking day", {"account_closed": 0.003}),
    "sepa_dd": Rail("sepa_dd", "SEPA Direct Debit", ("DE",), ("deposit",), False,
                    "euro direct debit on a signed mandate", {"insufficient_funds": 0.03, "mandate_revoked": 0.005},
                    needs_mandate=True),
}

TECHNICAL = {"timeout", "bank_unavailable"}      # retryable only after status is confirmed
FINAL = {"customer_cancelled", "wrong_reference", "account_closed", "insufficient_funds", "mandate_revoked"}


# Main bank holidays when batch transfers do not settle (public calendars; TARGET for euro rails).
_EASTER = [(3, 26), (3, 29)]                      # Good Friday and Easter Monday 2027
HOLIDAYS = {
    "SE": {date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26), date(2026, 12, 31), date(2027, 1, 1),
           date(2027, 1, 6), *(date(2027, m, d) for m, d in _EASTER), date(2027, 5, 6), date(2027, 6, 25),
           date(2027, 12, 24), date(2027, 12, 31)},
    "EUR": {date(2026, 12, 25), date(2026, 12, 26), date(2027, 1, 1), *(date(2027, m, d) for m, d in _EASTER),
            date(2027, 5, 1), date(2027, 12, 25), date(2027, 12, 26)},
    "NO": {date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26), date(2027, 1, 1), date(2027, 3, 25),
           *(date(2027, m, d) for m, d in _EASTER), date(2027, 5, 17)},
    "DK": {date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26), date(2027, 1, 1), date(2027, 3, 25),
           *(date(2027, m, d) for m, d in _EASTER), date(2027, 6, 5)},
}
CALENDAR = {"SE": "SE", "NO": "NO", "DK": "DK", "DE": "EUR", "FI": "EUR"}


def is_banking_day(d, country: str = "SE") -> bool:
    day = d.date() if isinstance(d, datetime) else d
    return day.weekday() < 5 and day not in HOLIDAYS[CALENDAR[country]]


def next_banking_day(d: datetime, country: str = "SE") -> datetime:
    d = d + timedelta(days=1)
    while not is_banking_day(d, country):
        d += timedelta(days=1)
    return d


def funds_available_at(rail: Rail, initiated: datetime, country: str = "SE") -> datetime:
    """When money is usable: seconds for instant rails (24/7), next banking day 12:00 for batch rails,
    one more banking day if sent after the cut-off, at a weekend or on a bank holiday."""
    if rail.instant:
        return initiated + timedelta(seconds=5)
    day = initiated
    if not is_banking_day(initiated, country) or initiated.time() >= CUTOFF:
        day = next_banking_day(day, country)
    return next_banking_day(day, country).replace(hour=CREDIT_TIME.hour, minute=0, second=0, microsecond=0)


def eta_text(rail: Rail, at: datetime, country: str) -> str:
    if rail.instant:
        return "within seconds, any time"
    t = funds_available_at(rail, at, country)
    return t.strftime("%a %d %b, around %H:%M")
