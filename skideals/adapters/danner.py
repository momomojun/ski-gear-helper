"""Danner 官网（www.danner.com，Magento 2；LaCrosse Footwear 旗下，母公司 ABC-Mart）。

2026-12-18 起：原来用的 Magento `/graphql` 接口被 Cloudflare 托管挑战（403 + `cf-mitigated: challenge`），不再请求它。
分类页 HTML（/men/hike、/women/hike；robots 允许）照常 200，但商品网格是前端用 Constructor.io 渲染的：
页面里的 `Lfi_ConstructorUi/js/view/plp` 配置写明了 browse 方式（group_id = "danner-2016/men/hike"）、
公开的前端 key、全局预过滤条件（websites=1，排除不可见商品）、隐藏字段（regular/final price 等）。
所以这里只做页面前端自己做的事：
    1. 读分类页 HTML，从里面取 key / 分组 / 预过滤 / 隐藏字段 / 价格字段名（不写死在代码里）；
    2. 调同一个 browse 接口：https://ac.cnstrc.com/browse/group_id/<分组>?key=…&pre_filter_expression=…&fmt_options[hidden_fields]=…
不枚举别的接口，不碰 /graphql；ac.cnstrc.com 没有 robots.txt（404）。这个接口如果也出现挑战 / 403，
Fetcher 会抛 BlockedError，按“被挡”处理（不再换路）。

接口没有尺码和库存，所以 sizes 为空、available 未知（None）。
价格：final_price（现价）/ regular_price（原价），字段名以页面 attributeMap 为准。
一个颜色一个商品（data.id = 原来 GraphQL 的 sku，external_id 不变）；标题里去掉颜色，同型号不同颜色归到一组比价。
Hike 分类里混有打猎款（"Skyridge Mossy Oak"）：用 exclude_title 正则去掉。

配置（config/categories.toml）：
  [danner.hiking_shoe]
  pages = [{ path = "/men/hike", gender = "men" }, { path = "/women/hike", gender = "women" }]
  exclude_title = "Mossy Oak|Realtree|Kryptek|Optifade"
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from urllib.parse import quote, urlencode

from ..net import FetchError
from .base import Adapter, RawProduct, to_float

API = "https://ac.cnstrc.com"
PER_PAGE = 100
MAX_PAGES = 10
_DECODER = json.JSONDecoder()


def split_color(name: str, color: str | None) -> str:
    """名称里去掉颜色（"Men's MTN45 Mid GTX Smoky Olive" + "Smoky Olive" → "Men's MTN45 Mid GTX"），
    这样同一型号的不同颜色能归成一组；名称里找不到这个颜色就原样返回。"""
    if not color:
        return name
    m = re.search(rf"(?<![\w]){re.escape(color)}(?![\w])", name, re.I)
    if not m:
        return name
    rest = " ".join((name[:m.start()] + " " + name[m.end():]).split())
    return rest if len(rest) >= 3 else name


def _json_after(html: str, key: str):
    i = html.find(f'"{key}":')
    if i < 0:
        return None
    try:
        return _DECODER.raw_decode(html, i + len(key) + 3)[0]
    except ValueError:
        return None


def parse_plp_config(html: str) -> dict | None:
    """分类页 → 前端 Constructor browse 配置；页面里找不到就返回 None。"""
    key = _json_after(html, "apiKey")
    name, value = _json_after(html, "filterName"), _json_after(html, "filterValue")
    if not (isinstance(key, str) and key.startswith("key_") and name and value):
        return None
    attrs = _json_after(html, "attributeMap") or {}
    return {
        "key": key,
        "filter_name": name,
        "filter_value": value,
        "pre_filter": _json_after(html, "globalPreFilters"),
        "hidden_fields": list(dict.fromkeys(_json_after(html, "hiddenFields") or [])),
        "regular_field": attrs.get("regular_price") or attrs.get("price") or "price",
        "final_field": attrs.get("final_price") or attrs.get("special_price") or "price",
        "name_field": attrs.get("name") or "name",
        "url_suffix": _json_after(html, "urlSuffix") or ".html",
    }


def browse_url(conf: dict, page: int, per_page: int = PER_PAGE) -> str:
    q = [("key", conf["key"]), ("page", str(page)), ("num_results_per_page", str(per_page))]
    if conf.get("pre_filter"):
        q.append(("pre_filter_expression", json.dumps(conf["pre_filter"], separators=(",", ":"))))
    q += [("fmt_options[hidden_fields]", f) for f in conf.get("hidden_fields") or []]
    return f"{API}/browse/{quote(conf['filter_name'], safe='')}/{quote(conf['filter_value'], safe='')}?{urlencode(q)}"


class DannerAdapter(Adapter):
    platform = "danner"

    def _results(self, conf: dict) -> Iterator[dict]:
        per = int(self.cfg.get("page_size", PER_PAGE))
        for page in range(1, MAX_PAGES + 1):
            data = self.fetcher.get_json(browse_url(conf, page, per))
            res = (data or {}).get("response") or {}
            items = res.get("results") or []
            yield from items
            total = int(res.get("total_num_results") or 0)
            if not items or page * per >= total:
                return
        self.mark_incomplete(f"达到分页预算 {MAX_PAGES}")

    def fetch(self) -> Iterator[RawProduct]:
        skip = re.compile(self.cfg["exclude_title"], re.I) if self.cfg.get("exclude_title") else None
        seen: dict[str, RawProduct] = {}
        for spec in self.cfg.get("pages") or []:
            path, gender = spec["path"], spec.get("gender")
            try:
                conf = parse_plp_config(self.fetcher.get_html(self.base_url + path))
                if conf is None:
                    raise FetchError(self.base_url + path, None, "分类页里没有 Constructor browse 配置（网站可能改版）")
                n = total = 0
                for item in self._results(conf):
                    total += 1
                    raw = self._to_raw(item.get("data") or {}, conf, gender, skip)
                    if raw is None:
                        continue
                    old = seen.get(raw.external_id)
                    if old is not None:   # 同一个商品出现在男女两个分类 = 中性款
                        if gender and old.gender_hint not in (None, gender):
                            old.gender_hint = "unisex"
                        continue
                    seen[raw.external_id] = raw
                    n += 1
                self.log(f"[{self.rid}] {self.category} {path}: {total} 个商品，收 {n} 个")
            except FetchError as e:
                self.record_fetch_error(e)
        yield from seen.values()

    def _to_raw(self, d: dict, conf: dict, gender: str | None, skip) -> RawProduct | None:
        pid = str(d.get("id") or "").strip()
        name = " ".join(str(d.get(conf["name_field"]) or d.get("name_default_danner") or "").split())
        if not pid or not name or (skip and skip.search(name)) or not self.wanted(name):
            return None
        price = to_float(d.get(conf["final_field"]))
        regular = to_float(d.get(conf["regular_field"]))
        if not price:
            return None
        color = (d.get("color_global") or "").strip() or None
        url_key = d.get("url_key_global")
        url = f"{self.base_url}/{url_key}{conf['url_suffix']}" if url_key else self.base_url
        extra = {"site_title": name, "colors": [color] if color else []}
        if d.get("model_name_global"):
            extra["model_name"] = d["model_name_global"]
        if self.cfg.get("shoe_size_system"):
            extra["shoe_size_system"] = self.cfg["shoe_size_system"]
        return RawProduct(
            retailer_id=self.rid,
            external_id=pid,
            url=url,
            title=split_color(name, color),
            price=price,
            compare_at=regular if regular and regular > price + 0.5 else None,
            currency="USD",
            vendor="Danner",
            product_type=d.get("product_class_global"),
            image=d.get("image_url"),
            available=None,
            gender_hint=gender,
            category=self.category,
            extra=extra,
        )
