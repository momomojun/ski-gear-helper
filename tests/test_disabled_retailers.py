"""2026-12-18 复查的 7 家网站：真被挡 / 站方要求正规接口的停用并写明原因；能抓的保持启用。"""
import re

from skideals.config import load_retailers

DISABLED = {"backcountry", "steepandcheap", "levelnine", "sportconrad", "stance"}


def test_blocked_retailers_disabled_with_reason_and_date():
    by_id = {r["id"]: r for r in load_retailers()}
    for rid in DISABLED:
        r = by_id[rid]
        assert r["enabled"] is False, rid
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", r["disabled_on"]), rid
        assert len(r["disabled_reason"]) > 20, rid
    assert by_id["danner"]["enabled"] and by_id["bobssportschalet"]["enabled"]


def test_disabled_reason_requires_disabled():
    for r in load_retailers():
        if r.get("disabled_reason"):
            assert r["enabled"] is False, r["id"]


def test_trust_api_exposes_disabled_reason(monkeypatch, tmp_path):
    from skideals import db, server, trust
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(trust, "cached", lambda domain: None)
    monkeypatch.setattr(trust, "due_diligence", lambda domain: None)
    db.init()
    rows = {r["id"]: r for r in server.api_trust_retailers()}
    assert rows["backcountry"]["disabled_reason"].startswith("AWS WAF")
    assert rows["backcountry"]["disabled_on"] == "2026-12-18"
    assert rows["danner"]["disabled_reason"] is None
