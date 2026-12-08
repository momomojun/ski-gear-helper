"""汇率（以美元为基准）。优先欧洲央行参考汇率（frankfurter.dev），备用 open.er-api.com，每天缓存一次。"""
from __future__ import annotations

import json
import os

from . import db
from .net import Fetcher

CURRENCIES = ["JPY", "CNY", "EUR", "CAD", "GBP", "CHF", "SEK", "NOK", "AUD"]
# 两个接口都连不上、数据库里也没有缓存时才用这组“兜底”汇率（界面上会提示是估算值）
FALLBACK = {
    "USD": 1.0,
    "JPY": 150.0,
    "CNY": 7.15,
    "EUR": 0.92,
    "CAD": 1.38,
    "GBP": 0.79,
    "CHF": 0.88,
    "SEK": 10.6,
    "NOK": 10.8,
    "AUD": 1.54,
}


def _fetch() -> tuple[dict, str]:
    f = Fetcher(min_interval=0.5, retries=1, timeout=15)
    try:
        d = f.get_json("https://api.frankfurter.dev/v1/latest", params={"from": "USD", "to": ",".join(CURRENCIES)},
                       check_robots=False)
        return {"USD": 1.0, **d["rates"]}, f"欧洲央行参考汇率 {d.get('date', '')}"
    except Exception:
        d = f.get_json("https://open.er-api.com/v6/latest/USD", check_robots=False)
        return {"USD": 1.0, **{c: d["rates"][c] for c in CURRENCIES if c in d.get("rates", {})}}, "open.er-api.com"


def refresh(force: bool = False) -> dict:
    day = db.today()
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM fx WHERE day=?", (day,)).fetchone()
        if row and not force:
            cached = json.loads(row["rates_json"])
            if all(c in cached for c in CURRENCIES):
                return cached
        rates, source = _fetch()
        merged = {**FALLBACK, **rates}
        conn.execute("INSERT OR REPLACE INTO fx(day, base, rates_json, source) VALUES(?,?,?,?)",
                     (day, "USD", json.dumps(merged), source))
        return merged


def current() -> dict:
    """返回 {"rates": {...}, "day": ..., "source": ..., "fallback": bool}，优先用今天，其次最近一次缓存。"""
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM fx ORDER BY day DESC LIMIT 1").fetchone()
    need_refresh = row is None or row["day"] != db.today()
    if row is not None and not need_refresh:
        try:
            cached = json.loads(row["rates_json"])
            if not all(c in cached for c in CURRENCIES):
                need_refresh = True
        except Exception:
            need_refresh = True
    if need_refresh and not os.environ.get("SKIDEALS_OFFLINE"):
        try:
            refresh(force=True)
            with db.connect() as conn:
                row = conn.execute("SELECT * FROM fx ORDER BY day DESC LIMIT 1").fetchone()
        except Exception:
            pass
    if row is None:
        return {"rates": dict(FALLBACK), "day": None, "source": "兜底估算值（未能联网获取汇率）", "fallback": True}
    rates = {**FALLBACK, **json.loads(row["rates_json"])}
    return {"rates": rates, "day": row["day"], "source": row["source"], "fallback": False}


def to_usd(amount: float | None, currency: str | None, rates: dict) -> float | None:
    if amount is None:
        return None
    cur = (currency or "USD").upper()
    if cur == "USD":
        return round(float(amount), 2)
    r = rates.get(cur) or FALLBACK.get(cur)
    return round(float(amount) / r, 2) if r else None
