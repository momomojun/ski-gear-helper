"""抓取前后的健康对比。只读数据库，只用标准库，输出 JSON。

    PY <技能目录>/scripts/health.py save  data/crawl-baseline.json     抓取前：存每个 网站×分类 的商品数和商品 id
    PY <技能目录>/scripts/health.py check data/crawl-baseline.json     抓取后：列出要修的、要跳过的

check 的分类（规则写死在这里，不靠判断）：
  skip    状态 blocked / robots：被反爬拦截或 robots.txt 禁止。抓取礼仪问题，不修、不绕过，只报告
  repair  状态 error；状态 empty 且基线有商品；或 网站×分类 商品数掉到基线的 50% 以下（基线 ≥ 20）：多半是网站改版，进入修复
  known_empty  状态 empty 但基线里本来就没有商品：长期为空的分类，不算这次的退化，只列出来
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
import sys
from datetime import datetime
from pathlib import Path

DROP_RATIO = 0.5
DROP_MIN_BASE = 20
SKIP = ("blocked", "robots")
REPAIR = ("error", "empty")


def read(db: Path) -> dict:
    with closing(sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True)) as c:
        enabled = {r[0]: json.loads(r[1] or "{}") for r in c.execute(
            "SELECT id, cats_json FROM retailers WHERE enabled=1")}
        counts = {f"{r[0]}/{r[1]}": r[2] for r in c.execute(
            "SELECT retailer_id, category, COUNT(*) FROM listings WHERE active=1 GROUP BY 1, 2")}
        ids: dict[str, list] = {}
        for rid, ext in c.execute("SELECT retailer_id, external_id FROM listings WHERE active=1 ORDER BY 1, 2"):
            ids.setdefault(rid, []).append(ext)
        day = (c.execute("SELECT MAX(last_seen) FROM listings").fetchone()[0] or "")[:10]
    counts = {k: v for k, v in counts.items() if k.split("/")[0] in enabled}
    return {"data_day": day or None, "cats": enabled, "by_site_cat": counts,
            "ids": {k: v for k, v in ids.items() if k in enabled}}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["save", "check"])
    ap.add_argument("baseline")
    ap.add_argument("--db", default="data/skideals.db")
    a = ap.parse_args()
    db = Path(a.db)
    if not db.exists():
        print(json.dumps({"error": f"找不到数据库 {db}（在项目根目录运行，或用 --db 指定）"}, ensure_ascii=False))
        return 1
    now = read(db)
    if a.action == "save":
        Path(a.baseline).write_text(json.dumps({"saved_at": datetime.now().isoformat(timespec="seconds"),
                                                "data_day": now["data_day"], "by_site_cat": now["by_site_cat"],
                                                "ids": now["ids"]}, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"saved": a.baseline, "sites": len(now["ids"]),
                          "active_listings": sum(now["by_site_cat"].values())}, ensure_ascii=False))
        return 0
    base = json.loads(Path(a.baseline).read_text(encoding="utf-8"))
    before, cur = base["by_site_cat"], now["by_site_cat"]
    skip, repair, known_empty = [], [], []
    for rid, cats in sorted(now["cats"].items()):
        for cat, st in sorted(cats.items()):
            status, key = st.get("status"), f"{rid}/{cat}"
            item = {"key": key, "status": status, "before": before.get(key, 0), "now": cur.get(key, 0),
                    "msg": (st.get("msg") or "")[:200]}
            if status in SKIP:
                skip.append(item)
            elif status == "empty" and not item["before"]:
                known_empty.append(item)
            elif status in REPAIR:
                repair.append({**item, "reason": status})
    flagged = {r["key"] for r in repair} | {s["key"] for s in skip} | {k["key"] for k in known_empty}
    for key, b in sorted(before.items()):
        if key in flagged or key.split("/")[0] not in now["cats"]:
            continue
        if b >= DROP_MIN_BASE and cur.get(key, 0) < b * DROP_RATIO:
            st = now["cats"][key.split("/")[0]].get(key.split("/", 1)[1], {})
            repair.append({"key": key, "status": st.get("status"), "before": b, "now": cur.get(key, 0),
                           "msg": (st.get("msg") or "")[:200], "reason": f"drop<{DROP_RATIO:.0%}"})
    tb = sum(before.get(k, 0) for k in set(before) if k.split("/")[0] in now["cats"])
    tn = sum(cur.values())
    print(json.dumps({"active_listings": {"before": tb, "now": tn, "delta": tn - tb},
                      "sites_with_data": len({k.split("/")[0] for k, v in cur.items() if v}),
                      "repair": repair, "skip": skip, "known_empty": known_empty,
                      "repair_sites": sorted({r["key"].split("/")[0] for r in repair}),
                      "rules": {"drop_ratio": DROP_RATIO, "drop_min_base": DROP_MIN_BASE,
                                "skip_status": SKIP, "repair_status": REPAIR}}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    raise SystemExit(main())
