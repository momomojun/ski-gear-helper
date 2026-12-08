"""户外/滑雪大牌官网适配器 (Salomon, Fischer, Head, Norrøna, Osprey 等)。

品牌官网特性：
1. 部分品牌官网商品页规范植入了 Schema.org JSON-LD（@graph / Product / ProductGroup / ItemList）；
2. 分类页有时会放一个“分类概览 Product（AggregateOffer 价格区间）”，不能误当成单个商品；
3. 列表页 ItemList 中的商品链接优先于页面杂项链接，避免预算被导航链接占满；
4. 完整支持币种检测与浏览器回退。
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser

from ..currency import detect_html_currency
from ..models import RawProduct
from .base import Adapter
from .schema_org import extract_json_ld, is_product_type, parse_product_json

_CATEGORY_OVERVIEW_NAMES = frozenset({
    "alpine skis", "skis", "ski boots", "ski bindings", "clothing", "helmets", "goggles",
    "helmets & back protection", "backpacks", "jackets", "pants", "gloves", "poles",
})


def _is_category_summary_product(obj: dict, category_url: str, has_itemlist: bool) -> bool:
    """判断分类页上的 Product JSON-LD 是否只是“整页概览”（而非具体商品）。"""
    pname = str(obj.get("name") or "").strip().lower()
    if pname in _CATEGORY_OVERVIEW_NAMES:
        return True
    if obj.get("sku") or obj.get("mpn") or obj.get("hasVariant"):
        return False
    offers = obj.get("offers")
    # 分类概览常见形式：没有 SKU，且 offers 是 AggregateOffer 区间报价，或页面同时有 ItemList
    if isinstance(offers, dict) and offers.get("@type") == "AggregateOffer" and not offers.get("offers"):
        return True
    if isinstance(offers, list) and offers and isinstance(offers[0], dict) and offers[0].get("@type") == "AggregateOffer":
        return True
    if has_itemlist and not obj.get("sku"):
        return True
    obj_url = str(obj.get("url") or "").rstrip("/")
    if obj_url and obj_url == category_url.rstrip("/"):
        return True
    return False


class OutdoorBrandAdapter(Adapter):
    platform = "outdoor_brand"

    def fetch(self) -> Iterator[RawProduct]:
        self.mark_incomplete("仅覆盖配置入口，未验证完整分页")
        categories = self.cfg.get("categories") or self.cfg.get("pages") or []
        if isinstance(categories, str):
            categories = [categories]

        brand_name = self.cfg.get("brand") or self.cfg.get("name")
        max_items = int(self.cfg.get("max_items", 40))
        seen_urls: set[str] = set()

        for item in categories:
            path = item.get("path") if isinstance(item, dict) else str(item)
            gender_hint = item.get("gender") if isinstance(item, dict) else None
            url = urljoin(self.base_url + "/", path.lstrip("/"))

            try:
                html = self.fetcher.get_html(url)
            except Exception as e:
                self.record_fetch_error(e)
                continue

            page_cur = self.resolve_currency(detect_html_currency(html))
            products: list[RawProduct] = []
            pdp_from_list: list[str] = []
            objs = extract_json_ld(html)
            has_itemlist = any(o.get("@type") == "ItemList" for o in objs)

            # 1. 尝试直接从列表页获取内嵌的 Schema.org JSON-LD
            for obj in objs:
                if obj.get("@type") == "ItemList" and isinstance(obj.get("itemListElement"), list):
                    for elem in obj["itemListElement"]:
                        if not isinstance(elem, dict):
                            continue
                        tgt = elem.get("item")
                        if isinstance(tgt, dict):
                            p = parse_product_json(tgt, self.base_url, self.category, default_currency=page_cur)
                            if p:
                                products.append(p)
                        elif isinstance(tgt, str) and tgt.strip():
                            pdp_from_list.append(urljoin(url, tgt.strip()))
                        elif elem.get("url"):
                            pdp_from_list.append(urljoin(url, elem["url"]))
                elif is_product_type(obj.get("@type")):
                    if not _is_category_summary_product(obj, url, has_itemlist):
                        p = parse_product_json(obj, self.base_url, self.category, default_currency=page_cur)
                        if p:
                            products.append(p)

            eligible = [p for p in products if self.wanted(p.title)]

            # 2. 如果列表页未内嵌符合条件的数据，按顺序优先抓取 ItemList 链接，其次补充页面商品链接
            if not eligible:
                ordered_links: list[str] = []
                seen_in_cat: set[str] = set()
                for link in pdp_from_list:
                    if link not in seen_in_cat and urlsplit(link).netloc == urlsplit(self.base_url).netloc:
                        seen_in_cat.add(link)
                        ordered_links.append(link)

                if not ordered_links:
                    tree = LexborHTMLParser(html)
                    fallback_links: set[str] = set()
                    for a in tree.css("a[href]"):
                        href = a.attributes.get("href") or ""
                        full_link = urljoin(url, href)
                        if urlsplit(full_link).netloc == urlsplit(self.base_url).netloc and self._is_brand_pdp(full_link):
                            fallback_links.add(full_link)
                    ordered_links = sorted(fallback_links)

                if len(ordered_links) > max_items:
                    self.mark_incomplete(f"达到商品详情预算 {max_items}")

                count = 0
                for link in ordered_links[:max_items]:
                    if link in seen_urls:
                        continue
                    seen_urls.add(link)
                    try:
                        pdp_html = self.fetcher.get_html(link)
                    except Exception as e:
                        self.record_fetch_error(e)
                        continue
                    pdp_cur = self.resolve_currency(detect_html_currency(pdp_html) or page_cur)
                    for obj in extract_json_ld(pdp_html):
                        if is_product_type(obj.get("@type")):
                            p = parse_product_json(obj, link, self.category, default_currency=pdp_cur)
                            if p and self.wanted(p.title):
                                p.retailer_id = self.rid
                                p.url = link
                                if gender_hint and not p.gender_hint:
                                    p.gender_hint = gender_hint
                                if brand_name and not p.vendor:
                                    p.vendor = brand_name
                                yield p
                                count += 1
                                break
                self.log(f"[{self.rid}/{self.category}] {path}: 抓取商品详情页，产出 {count} 个商品")
                continue

            # 3. 产出列表页直接提取的结果
            count = 0
            for p in eligible:
                p.retailer_id = self.rid
                if gender_hint and not p.gender_hint:
                    p.gender_hint = gender_hint
                if brand_name and not p.vendor:
                    p.vendor = brand_name
                yield p
                count += 1
            self.log(f"[{self.rid}/{self.category}] {path}: 列表页直接产出 {count} 个商品")

    def _is_brand_pdp(self, url: str) -> bool:
        """初筛是否为商品详情页链接（排除分类导航路径）。"""
        u = url.lower()
        if any(x in u for x in ("cart", "checkout", "account", "login", "search", "stores", "help", "about",
                                "contact", "/service/", "/c/", "/collections/", "/category/", "/shop-by")):
            return False
        return bool(re.search(r"/(?:product|shop|p)/|[a-z0-9-]+-p\d+|\.html$|/(?:jackets?|pants?|bibs?|fleece|goggles?|helmets?)/[a-z0-9-]+|/[a-z0-9-]+/[a-z0-9]{5,14}$", u))
