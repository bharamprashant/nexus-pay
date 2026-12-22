"""HTTP API and dashboard. Run: uvicorn nexuspay.app:app"""
from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .analytics import experiment, explain, health, metrics, reconcile, simulate
from .engine import Engine
from .rails import RAILS

app = FastAPI(title="Nexus Pay", version="0.1.0",
              description="Deposits and withdrawals simulator for a Nordic investment platform. Synthetic data only.")
STATE = {"engine": None}
LOCK = threading.Lock()


def engine() -> Engine:
    with LOCK:
        if STATE["engine"] is None:
            e = Engine(7)
            simulate(e, 300, 10)
            STATE["engine"] = e
    return STATE["engine"]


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


@app.get("/v1/experiments")
def get_experiment():
    return experiment(engine())


@app.get("/v1/health")
def get_health():
    return health(engine())


@app.get("/v1/reconciliation")
def get_recon():
    return reconcile(engine())


@app.get("/v1/payments")
def list_payments(status: str | None = None, limit: int = 50):
    ps = [engine().to_dict(p) for p in engine().payments.values() if status in (None, p.status)]
    return ps[-min(limit, 500):]


@app.get("/v1/payments/{pid}/explain")
def get_explain(pid: str):
    if pid not in engine().payments:
        raise HTTPException(404, "unknown payment")
    return explain(engine(), pid)


class Withdrawal(BaseModel):
    customer_id: str
    rail: str
    amount: float = Field(gt=0, le=10_000_000)
    account_number: str
    payee_name: str


@app.post("/v1/withdrawals")
def post_withdrawal(w: Withdrawal):
    e = engine()
    if w.customer_id not in e.customers or w.rail not in RAILS:
        raise HTTPException(400, "unknown customer or rail")
    return e.to_dict(e.withdraw(w.customer_id, w.rail, w.amount, w.account_number, w.payee_name, datetime(2027, 1, 22, 10)))


@app.post("/v1/payments/{pid}/approve")
def post_approve(pid: str, approver: str = "reviewer"):
    try:
        return engine().to_dict(engine().approve(pid, approver, datetime(2027, 1, 22, 10, 5)))
    except (KeyError, ValueError) as ex:
        raise HTTPException(400, str(ex))


@app.get("/v1/audit/verify")
def verify():
    return engine().audit.verify()


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return (Path(__file__).parent / "dashboard.html").read_text()
