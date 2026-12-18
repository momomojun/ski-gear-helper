"""2026-12 新增的 6 家网站：配置完整、都是 Shopify、有人工调查记录。"""
import json
from pathlib import Path

from skideals.config import CONFIG_DIR, load_retailers

NEW = {"gearwest", "eriks", "outdoorsports", "mountainhigh", "wildhorn", "spy"}


def test_new_retailers_configured():
    r = {x["id"]: x for x in load_retailers()}
    dd = json.loads((CONFIG_DIR / "due_diligence.json").read_text(encoding="utf-8"))["retailers"]
    for rid in NEW:
        cfg = r[rid]
        assert cfg["enabled"] and cfg["adapter"] == "shopify" and cfg["currency"] == "USD" and cfg["country"] == "US"
        cats = {c for c, v in cfg["by_category"].items() if v.get("enabled", True) is not False}
        assert cats - {"ski"}, rid
        assert rid in dd and dd[rid]["sources"], rid


def test_mixed_or_empty_collections_left_out():
    r = {x["id"]: x for x in load_retailers()}
    assert "goggle" not in r["gearwest"]["by_category"]           # 空 collection
    assert not {"midlayer", "baselayer"} & set(r["eriks"]["by_category"])   # 保暖内衣和抓绒混在一页
    assert r["wildhorn"]["by_category"]["ski"]["enabled"] is False
