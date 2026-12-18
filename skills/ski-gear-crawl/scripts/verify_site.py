"""修复验收：一个网站修好、重抓之后，用写死的标准判断能不能算“修好了”。输出 JSON；全部通过退出码 0，否则 1。

    PY <技能目录>/scripts/verify_site.py <网站id> --baseline data/crawl-baseline.json

标准（不交给模型判断）：
  count      在架商品数 ≥ 基线的 80%（基线为 0 时要求 > 0）
  price      价格 > 0 的商品占比 ≥ 95%
  domain     所有商品链接的域名和 config/retailers.toml 里登记的域名一致（防止“修复”把数据指到别的网站或山寨站）
  overlap    和基线的商品 id 交集 ≥ 基线的 60%（防止解析到别的页面、别的商品）
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
import sys
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

MIN_COUNT = 0.8
MIN_PRICE = 0.95
MIN_OVERLAP = 0.6


def site(host: str) -> str:
    host = (host or "").lower().split(":")[0].removeprefix("www.")
    return ".".join(host.split(".")[-2:])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("retailer")
    ap.add_argument("--baseline", required=True)
    ap.add_argument("--db", default="data/skideals.db")
    ap.add_argument("--config", default="config/retailers.toml")
    a = ap.parse_args()
    with open(a.config, "rb") as f:
        cfg = {r["id"]: r for r in tomllib.load(f).get("retailers", [])}
    if a.retailer not in cfg:
        print(json.dumps({"retailer": a.retailer, "pass": False, "error": "retailers.toml 里没有这个 id"},
                         ensure_ascii=False))
        return 1
    want = site(urlsplit(cfg[a.retailer]["url"]).netloc)
    base = json.loads(Path(a.baseline).read_text(encoding="utf-8"))
    base_ids = set(base.get("ids", {}).get(a.retailer, []))
    with closing(sqlite3.connect(f"file:{Path(a.db).resolve().as_posix()}?mode=ro", uri=True)) as c:
        rows = c.execute("SELECT external_id, price, url FROM listings WHERE retailer_id=? AND active=1",
                         (a.retailer,)).fetchall()
    n = len(rows)
    priced = sum(1 for r in rows if (r[1] or 0) > 0)
    off = [r[2] for r in rows if site(urlsplit(r[2] or "").netloc) != want]
    ids = {r[0] for r in rows}
    checks = []

    def check(name, ok, value, threshold, detail=""):
        checks.append({"name": name, "pass": bool(ok), "value": value, "threshold": threshold, "detail": detail})

    nb = len(base_ids)
    check("count", n >= nb * MIN_COUNT if nb else n > 0, n, f">= {MIN_COUNT:.0%} × {nb}" if nb else "> 0")
    check("price", n and priced / n >= MIN_PRICE, round(priced / n, 3) if n else 0, f">= {MIN_PRICE:.0%}")
    check("domain", n and not off, len(off), f"0 个链接不在 {want}", "；".join(off[:3]))
    if nb:
        ov = len(ids & base_ids) / nb
        check("overlap", ov >= MIN_OVERLAP, round(ov, 3), f">= {MIN_OVERLAP:.0%}")
    else:
        check("overlap", True, None, "基线没有这个网站，跳过")
    ok = all(c["pass"] for c in checks)
    print(json.dumps({"retailer": a.retailer, "pass": ok, "active_listings": n, "baseline_listings": nb,
                      "checks": checks}, ensure_ascii=False, indent=1))
    return 0 if ok else 1


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    raise SystemExit(main())
