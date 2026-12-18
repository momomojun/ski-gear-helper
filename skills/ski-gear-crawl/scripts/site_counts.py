"""每个网站的在架商品数：抓取前后各存一份，对比哪些网站商品数异常下降。只读数据库，只用标准库。

    python site_counts.py save  <输出.json>  [--db data/skideals.db]
    python site_counts.py diff  <抓取前.json> [--db data/skideals.db] [--drop 0.3]

diff 列出：抓取前有商品、现在掉了 --drop（默认 30%）以上的网站，以及最近一次状态是 error/blocked/robots/empty 的网站。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


def counts(db: Path) -> dict:
    with sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True) as c:
        rows = c.execute("""SELECT r.id, r.enabled, r.last_status, r.last_msg, COUNT(l.id)
                            FROM retailers r LEFT JOIN listings l ON l.retailer_id=r.id AND l.active=1
                            GROUP BY r.id ORDER BY r.id""").fetchall()
    return {r[0]: {"enabled": r[1], "status": r[2], "msg": (r[3] or "")[:200], "n": r[4]} for r in rows}


def main() -> int:
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["save", "diff"])
    ap.add_argument("file")
    ap.add_argument("--db", default="data/skideals.db")
    ap.add_argument("--drop", type=float, default=0.3)
    a = ap.parse_args()
    db = Path(a.db)
    if not db.exists():
        print(f"找不到数据库 {db}（在项目根目录运行，或用 --db 指定）")
        return 1
    now = counts(db)
    if a.action == "save":
        Path(a.file).write_text(json.dumps(now, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"已保存 {len(now)} 个网站的商品数到 {a.file}")
        return 0
    before = json.loads(Path(a.file).read_text(encoding="utf-8"))
    drops, failed = [], []
    for rid, cur in now.items():
        if not cur["enabled"]:
            continue
        old = before.get(rid, {}).get("n", 0)
        if old and cur["n"] < old * (1 - a.drop):
            drops.append((rid, old, cur["n"], cur["status"], cur["msg"]))
        if cur["status"] in ("error", "blocked", "robots", "empty"):
            failed.append((rid, cur["status"], cur["msg"]))
    total_before = sum(before.get(k, {}).get("n", 0) for k, v in now.items() if v["enabled"])
    total_now = sum(v["n"] for k, v in now.items() if v["enabled"])
    print(f"在架商品：抓取前 {total_before}，现在 {total_now}（{total_now - total_before:+d}）")
    print(f"\n商品数下降超过 {a.drop:.0%} 的网站（{len(drops)} 家）：")
    for rid, old, n, st, msg in sorted(drops, key=lambda d: d[2] - d[1]):
        print(f"  {rid}: {old} → {n}  状态 {st}  {msg}")
    print(f"\n最近一次抓取失败的网站（{len(failed)} 家）：")
    for rid, st, msg in failed:
        print(f"  {rid}: {st}  {msg}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
