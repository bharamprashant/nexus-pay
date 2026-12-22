"""HTTP API and pages. Run: uvicorn nexuspay.app:app"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import __version__
from .analytics import (customer_status, decision_log, deposit_options, experiment, explain, health, incidents,
                        iso20022, metric_tree, metrics, recon_cases, reconcile, resolve_case, shadow_migration,
                        simulate, sla_report, trends, withdrawal_options)
from .content import COMPLIANCE, PRODUCT, RELEASES
from .engine import Engine
from .rails import RAILS

app = FastAPI(title="Nexus Pay", version=__version__,
              description="Deposits and withdrawals for a Nordic investment platform. Synthetic data only.")
WRITES: dict[str, list[float]] = {}
WRITE_LIMIT = 60                     # write requests per client per minute on the public demo


@app.middleware("http")
async def limit_writes(request, call_next):
    import time
    from fastapi.responses import JSONResponse
    if request.method == "POST":
        ip = request.headers.get("x-forwarded-for", request.client.host if request.client else "?").split(",")[0].strip()
        now = time.time()
        hits = [t for t in WRITES.get(ip, []) if now - t < 60]
        if len(hits) >= WRITE_LIMIT:
            return JSONResponse({"detail": "Too many requests; please wait a minute."}, status_code=429)
        WRITES[ip] = hits + [now]
        if len(WRITES) > 5000:
            WRITES.clear()
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    return response
STATE = {"engine": None}
LOCK = threading.Lock()
NOW = datetime(2027, 1, 22, 10, 0)          # the demo's "today", just after the simulated period
PAGES = Path(__file__).parent / "pages"


def engine() -> Engine:
    with LOCK:
        if STATE["engine"] is None:
            e = Engine(7)
            simulate(e, 300, 10)
            STATE["engine"] = e
    return STATE["engine"]


def _payment(pid: str) -> Engine:
    e = engine()
    if pid not in e.payments:
        raise HTTPException(404, "unknown payment")
    return e


def _customer(cid: str) -> Engine:
    e = engine()
    if cid not in e.customers:
        raise HTTPException(404, "unknown customer")
    return e


# ---------------------------------------------------------------- simulation and operations
@app.post("/v1/reset")
def reset(seed: int = 7, customers: int = 300, days: int = 10):
    if not (1 <= customers <= 2000 and 1 <= days <= 30):
        raise HTTPException(400, "customers 1-2000, days 1-30")
    e = Engine(seed)
    result = simulate(e, customers, days)     # build fully before swapping in, so readers never see half a run
    with LOCK:
        STATE["engine"] = e
    return result


@app.get("/v1/rails")
def rails():
    return [{"code": r.code, "name": r.name, "countries": r.countries, "directions": r.directions,
             "instant": r.instant, "comparable_to": r.comparable_to, "fallback": r.fallback} for r in RAILS.values()]


@app.get("/v1/metrics")
def get_metrics():
    return metrics(engine())


@app.get("/v1/trends")
def get_trends():
    return trends(engine())


@app.get("/v1/experiments")
def get_experiment():
    return experiment(engine())


@app.get("/v1/health")
def get_health():
    return health(engine())


@app.get("/v1/sla")
def get_sla():
    return sla_report(engine())


@app.get("/v1/incidents")
def get_incidents():
    return incidents(engine())


@app.get("/v1/reconciliation")
def get_recon():
    return reconcile(engine())


@app.get("/v1/reconciliation/cases")
def get_cases():
    return recon_cases(engine())


class Resolution(BaseModel):
    owner: str = Field(min_length=1, max_length=60)
    resolution: str = Field(min_length=3, max_length=300)


@app.post("/v1/reconciliation/cases/{case_id}/resolve")
def post_resolve(case_id: str, r: Resolution):
    try:
        return resolve_case(engine(), case_id, r.owner, r.resolution)
    except KeyError:
        raise HTTPException(404, "unknown case")
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.get("/v1/migration")
def get_migration():
    return shadow_migration()


@app.get("/v1/payments")
def list_payments(status: str | None = None, limit: int = 50):
    ps = [engine().to_dict(p) for p in engine().payments.values() if status in (None, p.status)]
    return ps[-min(max(limit, 1), 500):]


@app.get("/v1/payments/{pid}/explain")
def get_explain(pid: str):
    return explain(_payment(pid), pid)


@app.get("/v1/payments/{pid}/iso20022")
def get_iso(pid: str):
    return iso20022(_payment(pid), pid)


@app.get("/v1/payments/{pid}/status")
def get_status(pid: str):
    return customer_status(_payment(pid), pid)


@app.post("/v1/payments/{pid}/approve")
def post_approve(pid: str, approver: str = "reviewer"):
    e = _payment(pid)
    try:
        return e.to_dict(e.approve(pid, approver[:60], NOW))
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.get("/v1/audit/verify")
def verify():
    return engine().audit.verify()


# ---------------------------------------------------------------- customer journeys
@app.get("/v1/customers")
def list_customers(country: str | None = None, limit: int = 40):
    cs = [c for c in engine().customers.values() if country in (None, c.country)]
    return [{"id": c.id, "name": c.name, "country": c.country, "account_type": c.account_type}
            for c in cs[:min(max(limit, 1), 200)]]


@app.get("/v1/customers/{cid}")
def get_customer(cid: str):
    e = _customer(cid)
    return e.customer_dict(e.customers[cid])


@app.get("/v1/customers/{cid}/deposit-options")
def get_deposit_options(cid: str):
    return deposit_options(_customer(cid), cid, NOW)


@app.get("/v1/customers/{cid}/withdrawal-options")
def get_withdrawal_options(cid: str):
    return withdrawal_options(_customer(cid), cid, NOW)


class Deposit(BaseModel):
    customer_id: str
    rail: str
    amount: float = Field(gt=0, le=1_000_000)


@app.post("/v1/deposits")
def post_deposit(d: Deposit):
    e = _customer(d.customer_id)
    if d.rail not in RAILS:
        raise HTTPException(400, "unknown payment method")
    p = e.deposit(d.customer_id, d.rail, d.amount, NOW)
    return customer_status(e, p.id)


class Withdrawal(BaseModel):
    customer_id: str
    rail: str
    amount: float = Field(gt=0, le=10_000_000)
    account_ref: str = Field(min_length=4, max_length=4, description="last 4 digits of a linked account")
    payee_name: str = Field(min_length=1, max_length=120)


@app.post("/v1/withdrawals")
def post_withdrawal(w: Withdrawal):
    e = _customer(w.customer_id)
    if w.rail not in RAILS:
        raise HTTPException(400, "unknown payment method")
    c = e.customers[w.customer_id]
    acct = next((a for a in c.accounts if a.number.endswith(w.account_ref)), None)
    number = acct.number if acct else "UNKNOWN" + w.account_ref
    p = e.withdraw(w.customer_id, w.rail, w.amount, number, w.payee_name, NOW)
    return customer_status(e, p.id)


class Link(BaseModel):
    customer_id: str
    account_number: str = Field(min_length=8, max_length=34)
    holder: str = Field(min_length=1, max_length=120)
    method: str


@app.post("/v1/accounts/link")
def post_link(l: Link):
    e = _customer(l.customer_id)
    try:
        a = e.link_account(l.customer_id, l.account_number.replace(" ", ""), l.holder, l.method, NOW)
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    return {"status": a.status, "verify_due": a.verify_due.isoformat(timespec="minutes"), "method": a.method,
            "message": f"We will confirm this account by {a.verify_due.strftime('%a %d %b, %H:%M')}. "
                       "Until then you can deposit, but withdrawals go only to accounts already verified."}


@app.post("/v1/accounts/verify-due")
def post_verify_due(days_ahead: int = 3):
    """Demo helper: fast-forward the clock and complete any account verifications now due."""
    return engine().verify_links(NOW + timedelta(days=min(max(days_ahead, 0), 10)))


# ---------------------------------------------------------------- product view
@app.get("/v1/product")
def get_product():
    return {**PRODUCT, "metric_tree": metric_tree(engine()), "decisions": decision_log(engine()),
            "compliance": COMPLIANCE, "releases": RELEASES}


# ---------------------------------------------------------------- pages
def _page(name: str) -> str:
    nav = (PAGES / "_nav.html").read_text().replace(f'data-p="{name}"', 'class="on"')
    return ((PAGES / f"{name}.html").read_text().replace("{{VERSION}}", __version__).replace("{{NAV}}", nav)
            .replace("{{HEAD}}", '<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
                                 '<link rel="stylesheet" href="/style.css"><link rel="icon" href="/favicon.svg" type="image/svg+xml">'))


@app.get("/favicon.svg")
@app.get("/favicon.ico")
def favicon():
    from fastapi.responses import Response
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="7" fill="#1f3864"/>'
           '<path d="M9 22V10l14 12V10" stroke="#fff" stroke-width="3" fill="none" stroke-linecap="round" stroke-linejoin="round"/></svg>')
    return Response(svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/style.css")
def style():
    from fastapi.responses import Response
    return Response((PAGES / "style.css").read_text(), media_type="text/css",
                    headers={"Cache-Control": "public, max-age=3600"})


@app.get("/", response_class=HTMLResponse)
def landing():
    return _page("index")


@app.get("/app", response_class=HTMLResponse)
def customer_app():
    return _page("app")


@app.get("/ops", response_class=HTMLResponse)
def ops():
    return _page("ops")


@app.get("/product", response_class=HTMLResponse)
def product():
    return _page("product")


@app.get("/architecture", response_class=HTMLResponse)
def architecture():
    return _page("architecture")
