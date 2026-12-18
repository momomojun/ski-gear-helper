"""Danner（分类页里的 Constructor.io 前端配置 + 公开 browse 接口）解析测试，字段裁剪自 2026-12-18 的真实响应。不联网。"""
import json
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from skideals.adapters.danner import DannerAdapter, browse_url, parse_plp_config, split_color
from skideals.net import BlockedError

PLP = (
    '<script type="text/x-magento-init">{"*":{"Lfi_ConstructorUi\\/js\\/context-provider":{"attributeMap":'
    '{"name":"name_default_danner","price":"regular_price_x0101_group_0","regular_price":"regular_price_x0101_group_0",'
    '"final_price":"final_price_x0101_group_0"},"hiddenFields":["model_name_global","regular_price_x0101_group_0",'
    '"regular_price_x0101_group_0","final_price_x0101_group_0"],"apiKey":"key_TEST123","storeId":1,"urlSuffix":".html",'
    '"globalPreFilters":{"and":[{"name":"websites","value":"1"},{"not":{"name":"visibility_default_danner","value":1}}]}}}}'
    '</script><script type="text/x-magento-init">{"*":{"Magento_Ui\\/js\\/core\\/app":{"components":{"cio-plp":'
    '{"config":{"mode":"browse","modeDetails":{"filterName":"group_id","filterValue":"danner-2016\\/%s","urlPath":"%s"}}}}}}}'
    '</script>'
)


def item(pid, name, color, final=270, regular=270, url_key=None):
    return {"data": {"id": pid, "name_default_danner": name, "color_global": color,
                     "url_key_global": url_key or name.lower().replace(" ", "-"),
                     "image_url": f"https://i.lfi.media/is/image/LaCrosse/lacrosse_large_thumb_2x/{pid}",
                     "regular_price_x0101_group_0": regular, "final_price_x0101_group_0": final,
                     "model_name_global": name.split(" ")[0], "product_class_global": "Hike"}}


MTN45 = item("32886", "Men's MTN45 Mid GTX Smoky Olive", "Smoky Olive")
TRAIL2650 = item("61300", "Women's Trail 2650 3\" Brown/Red", "Grey/Teal", final=114, regular=190)
N45 = item("32844", "N45 Low Ghost", "Ghost", 220, 220)
HUNT = item("30163", "Men's Skyridge Mossy Oak Original Bottomland", "Mossy Oak")
NOPRICE = item("1", "Mystery Boot", None, final=None, regular=None)


class FakeFetcher:
    def __init__(self, groups, per_page_total=None, blocked=False):
        self.groups, self.calls, self.blocked = groups, [], blocked

    def get_html(self, url, **kw):
        self.calls.append(url)
        path = urlsplit(url).path.strip("/")
        return PLP % (path, path)

    def get_json(self, url, **kw):
        self.calls.append(url)
        if self.blocked:
            raise BlockedError(url, 403, "anti-bot challenge")
        parts = urlsplit(url)
        group = unquote(parts.path.split("/browse/group_id/")[1])
        q = parse_qs(parts.query)
        page, per = int(q["page"][0]), int(q["num_results_per_page"][0])
        rows = self.groups[group]
        return {"response": {"total_num_results": len(rows), "results": rows[(page - 1) * per: page * per]}}


CFG = {"id": "danner", "url": "https://www.danner.com", "category": "hiking_shoe",
       "pages": [{"path": "/men/hike", "gender": "men"}, {"path": "/women/hike", "gender": "women"}],
       "exclude_title": "Mossy Oak|Realtree|Kryptek|Optifade"}


def run(groups, **cfg):
    f = FakeFetcher(groups, blocked=cfg.pop("blocked", False))
    a = DannerAdapter({**CFG, **cfg}, f, log=lambda _: None)
    return {p.external_id: p for p in a.fetch()}, f, a


def test_parse_plp_config_reads_frontend_browse_settings():
    conf = parse_plp_config(PLP % ("men/hike", "men/hike"))
    assert conf["key"] == "key_TEST123"
    assert (conf["filter_name"], conf["filter_value"]) == ("group_id", "danner-2016/men/hike")
    assert conf["final_field"] == "final_price_x0101_group_0" and conf["regular_field"] == "regular_price_x0101_group_0"
    assert conf["hidden_fields"] == ["model_name_global", "regular_price_x0101_group_0", "final_price_x0101_group_0"]
    assert conf["pre_filter"]["and"][0] == {"name": "websites", "value": "1"}
    assert parse_plp_config("<html>改版后的页面</html>") is None


def test_browse_url_uses_same_endpoint_and_params_as_page():
    conf = parse_plp_config(PLP % ("men/hike", "men/hike"))
    u = urlsplit(browse_url(conf, 2, 50))
    assert (u.scheme, u.netloc) == ("https", "ac.cnstrc.com")
    assert unquote(u.path) == "/browse/group_id/danner-2016/men/hike"
    q = parse_qs(u.query)
    assert q["key"] == ["key_TEST123"] and q["page"] == ["2"] and q["num_results_per_page"] == ["50"]
    assert json.loads(q["pre_filter_expression"][0]) == conf["pre_filter"]
    assert q["fmt_options[hidden_fields]"] == conf["hidden_fields"]
    assert "graphql" not in browse_url(conf, 1)


def test_fetch_pages_prices_colors_and_unisex():
    men = [MTN45, HUNT, N45, NOPRICE]
    out, f, a = run({"danner-2016/men/hike": men, "danner-2016/women/hike": [TRAIL2650, N45]}, page_size=2)
    assert set(out) == {"32886", "61300", "32844"}             # 打猎款被 exclude_title 去掉；没价格的不要
    assert not any("graphql" in c for c in f.calls)
    assert sum("ac.cnstrc.com" in c for c in f.calls) == 3      # 男款 4 个 / 每页 2 = 2 页，女款 1 页
    m = out["32886"]
    assert m.title == "Men's MTN45 Mid GTX" and m.extra["site_title"] == "Men's MTN45 Mid GTX Smoky Olive"
    assert m.extra["colors"] == ["Smoky Olive"] and m.vendor == "Danner" and m.gender_hint == "men"
    assert m.url == "https://www.danner.com/men's-mtn45-mid-gtx-smoky-olive.html"
    assert m.price == 270 and m.compare_at is None and m.available is None and m.sizes == []
    w = out["61300"]
    assert w.title == "Women's Trail 2650 3\" Brown/Red"           # 颜色不在名称里：标题原样
    assert w.price == 114 and w.compare_at == 190 and w.gender_hint == "women"
    assert out["32844"].gender_hint == "unisex"
    assert a.complete


def test_constructor_challenge_is_reported_as_blocked_without_fallback():
    out, f, a = run({}, blocked=True)
    assert out == {}
    assert all(isinstance(e, BlockedError) for e in a.fetch_errors) and len(a.fetch_errors) == 2
    assert not any("graphql" in c for c in f.calls)             # 不换路


@pytest.mark.parametrize("name,color,expected", [
    ("Mountain 600 Leaf 4.5\" Grizzly Brown/Rhodo Red GTX W", "Grizzly Brown/Rhodo Red", "Mountain 600 Leaf 4.5\" GTX W"),
    ("Men's Skyridge Mossy Oak Original Bottomland", "Brown/Camo", "Men's Skyridge Mossy Oak Original Bottomland"),
    ("Women's Danner Light Black", None, "Women's Danner Light Black"),
])
def test_split_color(name, color, expected):
    assert split_color(name, color) == expected
