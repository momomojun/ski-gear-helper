"""skills/ski-gear-crawl/scripts：健康对比和修复验收的规则（脚本独立运行、输出 JSON）。"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "ski-gear-crawl" / "scripts"


def _db(path: Path, listings, cats):
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE retailers(id TEXT PRIMARY KEY, enabled INTEGER, last_status TEXT, last_msg TEXT, cats_json TEXT)")
    c.execute("CREATE TABLE listings(id INTEGER PRIMARY KEY, retailer_id TEXT, external_id TEXT, category TEXT, "
              "price REAL, url TEXT, active INTEGER, last_seen TEXT)")
    c.execute("CREATE TABLE crawl_runs(id INTEGER PRIMARY KEY, started_at TEXT, status TEXT)")
    for rid, cj in cats.items():
        c.execute("INSERT INTO retailers VALUES(?,1,'ok','',?)", (rid, json.dumps(cj)))
    c.executemany("INSERT INTO listings(retailer_id, external_id, category, price, url, active, last_seen) "
                  "VALUES(?,?,?,?,?,1,'2026-12-01')", listings)
    c.commit()
    c.close()


def _run(*args, cwd=ROOT):
    r = subprocess.run([sys.executable, *map(str, args)], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    return r.returncode, json.loads(r.stdout)


def _items(rid, n, cat="ski", host="shop.example.com", price=100.0, start=0):
    return [(rid, f"{rid}-{i}", cat, price, f"https://{host}/p/{i}", ) for i in range(start, start + n)]


def test_health_save_and_check(tmp_path):
    db = tmp_path / "a.db"
    ok = {"ski": {"status": "ok"}, "boot": {"status": "ok"}}
    _db(db, _items("aaa", 30) + _items("aaa", 25, cat="boot") + _items("bbb", 10), {"aaa": ok, "bbb": {"ski": {"status": "ok"}}})
    base = tmp_path / "base.json"
    code, out = _run(SCRIPTS / "health.py", "save", base, "--db", db)
    assert code == 0 and out["active_listings"] == 65
    # 抓取后：aaa/ski 30→10（骤降）、aaa/boot 不变、bbb 被拦截
    db2 = tmp_path / "b.db"
    _db(db2, _items("aaa", 10) + _items("aaa", 25, cat="boot") + _items("bbb", 10),
        {"aaa": ok, "bbb": {"ski": {"status": "blocked", "msg": "anti-bot"}}})
    code, out = _run(SCRIPTS / "health.py", "check", base, "--db", db2)
    assert out["active_listings"] == {"before": 65, "now": 45, "delta": -20}
    assert [(r["key"], r["reason"]) for r in out["repair"]] == [("aaa/ski", "drop<50%")]
    assert [s["key"] for s in out["skip"]] == ["bbb/ski"] and out["repair_sites"] == ["aaa"]


def test_health_separates_known_empty_from_regressions(tmp_path):
    db, db2, base = tmp_path / "a.db", tmp_path / "b.db", tmp_path / "base.json"
    _db(db, _items("aaa", 30), {"aaa": {"ski": {"status": "ok"}, "sock": {"status": "empty"}}})
    _run(SCRIPTS / "health.py", "save", base, "--db", db)
    # ski 抓不到了（原来 30 个），sock 一直是空的
    _db(db2, _items("aaa", 30), {"aaa": {"ski": {"status": "empty"}, "sock": {"status": "empty"}}})
    _, out = _run(SCRIPTS / "health.py", "check", base, "--db", db2)
    assert [r["key"] for r in out["repair"]] == ["aaa/ski"]
    assert [k["key"] for k in out["known_empty"]] == ["aaa/sock"]


def test_verify_site_rules(tmp_path):
    cfg = tmp_path / "retailers.toml"
    cfg.write_text('[[retailers]]\nid = "aaa"\nname = "A"\nurl = "https://www.example.com"\n', encoding="utf-8")
    base_db, base = tmp_path / "base.db", tmp_path / "base.json"
    _db(base_db, _items("aaa", 20), {"aaa": {"ski": {"status": "ok"}}})
    _run(SCRIPTS / "health.py", "save", base, "--db", base_db)

    def verify(listings):
        db = tmp_path / f"v{len(list(tmp_path.glob('v*.db')))}.db"
        _db(db, listings, {"aaa": {"ski": {"status": "ok"}}})
        code, out = _run(SCRIPTS / "verify_site.py", "aaa", "--baseline", base, "--db", db, "--config", cfg)
        return code, {c["name"]: c["pass"] for c in out["checks"]}

    assert verify(_items("aaa", 20)) == (0, {"count": True, "price": True, "domain": True, "overlap": True})
    code, checks = verify(_items("aaa", 10))                       # 只剩一半
    assert code == 1 and not checks["count"]
    code, checks = verify(_items("aaa", 20, price=0))               # 没价格
    assert code == 1 and not checks["price"]
    code, checks = verify(_items("aaa", 20, host="evil.shop"))      # 链接跑到别的域名
    assert code == 1 and not checks["domain"]
    code, checks = verify(_items("aaa", 20, start=100))             # 商品全换了
    assert code == 1 and not checks["overlap"] and checks["count"]
