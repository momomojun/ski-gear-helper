"""针对框架重构（多币种、反爬识别、并发熔断、适配器修复、数据库修复与 API）的回归测试。"""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from skideals import catalog, crawl, db, fx
from skideals.adapters.base import Adapter
from skideals.adapters.outdoor_brand import OutdoorBrandAdapter
from skideals.adapters.schema_org import SchemaOrgAdapter, extract_cards_from_html
from skideals.currency import detect_currency_from_text, detect_html_currency, parse_money, resolve_currency
from skideals.models import RawProduct
from skideals.net import BlockedError, Fetcher, looks_blocked
from skideals.normalize import normalize


def test_parse_money_us_and_eu_formats():
    assert parse_money("1,299.95") == 1299.95
    assert parse_money("$499.00") == 499.0
    assert parse_money("499,95 €", currency_hint="EUR") == 499.95
    assert parse_money("1.299,95 €", currency_hint="EUR") == 1299.95
    assert parse_money("€ 1.299", currency_hint="EUR") == 1299.0
    assert parse_money("£615.91", currency_hint="GBP") == 615.91
    assert parse_money("0,00") is None


def test_currency_detection_and_resolution():
    assert detect_currency_from_text("Sale price: €149.00") == "EUR"
    assert detect_currency_from_text("£316.71") == "GBP"
    assert detect_currency_from_text("C$499.95") == "CAD"
    assert detect_currency_from_text("US$499.95") == "USD"
    assert detect_currency_from_text("$499.95") is None

    html_uk = '<html data-currency-code="GBP"><body>£299</body></html>'
    html_de = '<script>window.currencyIsoCode = "EUR";</script>'
    html_shop = '<script>Shopify.currency = {"active":"CAD","rate":"1.38"};</script>'
    assert detect_html_currency(html_uk) == "GBP"
    assert detect_html_currency(html_de) == "EUR"
    assert detect_html_currency(html_shop) == "CAD"

    assert resolve_currency("EUR", "USD", None) == "EUR"
    assert resolve_currency("EUR", "USD", "USD") == "USD"
    assert resolve_currency(None, "GBP", None) == "GBP"


def test_fx_converts_gbp_eur_cad_to_usd():
    rates = {"USD": 1.0, "EUR": 0.90, "GBP": 0.80, "CAD": 1.40}
    assert fx.to_usd(180.0, "EUR", rates) == 200.0
    assert fx.to_usd(200.0, "GBP", rates) == 250.0
    assert fx.to_usd(280.0, "CAD", rates) == 200.0
    # 即使传入旧缓存缺失 GBP，也会兜底而不返回 None
    assert fx.to_usd(79.0, "GBP", {"USD": 1.0, "EUR": 0.9}) is not None


def test_looks_blocked_catches_cloudflare_200_and_prevents_browser_false_positive():
    cf_200 = SimpleNamespace(
        url="https://skis.com/products/2707",
        status_code=200,
        text="<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>challenge-platform</body></html>",
    )
    assert looks_blocked(cf_200) is True

    # 浏览器降级返回仍是 Cloudflare 挑战页时，必须抛出 BlockedError 并记住 host 已不可绕过
    with patch("skideals.net.is_browser_available", return_value=True), \
         patch("skideals.net.fetch_with_browser", return_value=(cf_200.text, {})) as mock_bw:
        fetcher = Fetcher(min_interval=0.0, browser_fallback=True)
        st = fetcher._state("skis.com")

        class DummyResp:
            url = "https://skis.com/products/2707"
            status_code = 403
            text = "Just a moment... cf-chl"
            content = b"Just a moment... cf-chl"
            headers = {}

        st["session"] = SimpleNamespace(
            cookies=SimpleNamespace(set=lambda *a, **kw: None),
            get=lambda *a, **kw: DummyResp(),
        )
        with pytest.raises(BlockedError):
            fetcher.get("https://skis.com/products/2707", check_robots=False)
        assert st["browser_blocked"] is True
        # 第二次请求同一 host 不再重复启动浏览器
        with pytest.raises(BlockedError):
            fetcher.get("https://skis.com/products/2708", check_robots=False)
        assert mock_bw.call_count == 1


def test_schema_org_pagination_and_mixed_eur_usd():
    p1 = """
    <html data-currency-code="EUR">
    <div class="product-card">
      <input name="bit-gtag-id" value="1">
      <input name="bit-gtag-name" value="Atomic Bent 100 Skis">
      <input name="bit-gtag-price" value="450">
      <input name="bit-gtag-brand" value="Atomic">
      <a href="/en/p/1">Link</a>
      <div>Sale €450.00 MSRP €600.00</div>
    </div>
    <div class="pagination"><a href="/skis?p=2">2</a></div>
    </html>
    """
    p2 = """
    <html data-currency-code="EUR">
    <div class="product-card">
      <input name="bit-gtag-id" value="2">
      <input name="bit-gtag-name" value="Salomon QST 106 Skis">
      <input name="bit-gtag-price" value="499,95">
      <input name="bit-gtag-brand" value="Salomon">
      <a href="/en/p/2">Link</a>
      <div>Sale €499,95 MSRP €650,00</div>
    </div>
    </html>
    """

    class MockFetcher:
        def get_html(self, url, **kw):
            return p1 if url == "https://eu.shop/skis" else p2

    cfg = {"id": "eushop", "url": "https://eu.shop", "currency": "EUR", "category": "ski", "pages": ["/skis"]}
    items = list(SchemaOrgAdapter(cfg, MockFetcher(), log=lambda m: None).fetch())
    assert len(items) == 2
    assert items[0].currency == "EUR"
    assert items[1].price == 499.95
    assert items[1].compare_at == 650.0
    assert items[1].currency == "EUR"


def test_outdoor_brand_ignores_category_summary_and_prioritizes_itemlist():
    cat_html = """
    <html><head>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org",
      "@graph": [
        {
          "@type": "ItemList",
          "itemListElement": [
            {"@type": "ListItem", "position": 1, "url": "/en-us/product/qst-106/L49189000"}
          ]
        },
        {
          "@type": "Product",
          "name": "Helmets & Back Protection",
          "offers": [{"@type": "AggregateOffer", "lowPrice": 150, "highPrice": 400, "priceCurrency": "USD"}]
        }
      ]
    }
    </script>
    </head>
    <body>
      <a href="/en-us/c/accessories/caps">Caps</a>
      <a href="/en-us/product/qst-106/L49189000">QST 106</a>
    </body></html>
    """
    pdp_html = """
    <script type="application/ld+json">
    {
      "@type": "Product",
      "name": "QST 106 Skis",
      "sku": "L49189000",
      "brand": {"@type": "Brand", "name": "Salomon"},
      "offers": {"@type": "Offer", "price": "849.95", "priceCurrency": "USD"}
    }
    </script>
    """

    class MockFetcher:
        def __init__(self):
            self.calls = []

        def get_html(self, url, **kw):
            self.calls.append(url)
            if url.endswith("/skis"):
                return cat_html
            if url.endswith("/L49189000"):
                return pdp_html
            raise AssertionError(f"Should not fetch nav link {url}")

    cfg = {"id": "salomon", "url": "https://www.salomon.com", "brand": "Salomon",
           "category": "ski", "categories": ["/en-us/c/skis"], "max_items": 1}
    mf = MockFetcher()
    items = list(OutdoorBrandAdapter(cfg, mf, log=lambda m: None).fetch())
    assert len(items) == 1
    assert items[0].title == "QST 106 Skis"
    assert items[0].price == 849.95
    assert items[0].currency == "USD"


def test_db_repairs_historical_eur_gbp_and_catalog_exposes_original_currency(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "repair.db")
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setenv("SKIDEALS_OFFLINE", "1")
    db.init()
    with db.connect() as conn:
        conn.execute("INSERT INTO retailers(id,name,country,currency,enabled) VALUES('sportconrad','Sport Conrad','DE','EUR',1)")
        conn.execute("INSERT INTO retailers(id,name,country,currency,enabled) VALUES('glisshop','Glisshop','UK','GBP',1)")
        sc = normalize(RawProduct(retailer_id="sportconrad", external_id="sc1",
                                  url="https://www.sport-conrad.com/en/products/atomic-bent-100/1",
                                  title="Atomic Bent 100 Skis", price=450.0, currency="USD", category="ski"))
        gs = normalize(RawProduct(retailer_id="glisshop", external_id="gs1",
                                  url="https://www.glisshop.co.uk/skis/atomic/bent-100",
                                  title="Atomic Bent 100 Skis", price=400.0, currency="USD", category="ski"))
        db.save_listing(conn, sc, db.now_iso(), db.today())
        db.save_listing(conn, gs, db.now_iso(), db.today())
    # 重新 init() 触发历史错标币种自动修复
    db.init()
    with db.connect() as conn:
        rows = {r["retailer_id"]: r["currency"] for r in conn.execute("SELECT retailer_id, currency FROM listings")}
        assert rows == {"sportconrad": "EUR", "glisshop": "GBP"}
    cat = catalog.build("ski", force=True)
    offers = {o["r"]: o for o in cat["families"][0]["o"]}
    assert offers["sportconrad"]["oc"] == "EUR"
    assert offers["sportconrad"]["op"] == 450.0
    assert offers["sportconrad"]["p"] > 450.0   # 450 EUR 换算为 USD > 450
    assert offers["glisshop"]["oc"] == "GBP"
    assert offers["glisshop"]["op"] == 400.0
    assert offers["glisshop"]["p"] > 450.0      # 400 GBP 换算为 USD > 450


def test_crawl_circuit_breaker_skips_remaining_categories_when_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "cb.db")
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(crawl, "_log", lambda _: None)
    db.init()
    with db.connect() as conn:
        conn.execute("INSERT INTO retailers(id,name,enabled) VALUES('wafshop','WAF Shop',1)")

    calls = []

    class BlockedAdapter(Adapter):
        def fetch(self):
            calls.append(self.category)
            raise BlockedError(self.base_url, 403, "cf")

    monkeypatch.setattr(crawl, "get_adapter", lambda cfg, fetcher, log: BlockedAdapter(cfg, fetcher, log))
    cfg = {"id": "wafshop", "name": "WAF Shop", "url": "https://waf.test",
           "by_category": {"ski": {}, "boot": {}, "helmet": {}}}
    res = crawl.crawl_one(cfg, Fetcher(min_interval=0.0))
    # 首个分类遇到整站拦截后，剩余分类直接熔断跳过，不再重复请求
    assert len(calls) == 1
    assert res["status"] == "blocked"
    assert all(c["status"] == "blocked" for c in res["cats"])


def test_crawl_ski_filters_obvious_non_ski_garments(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "filt.db")
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(crawl, "_log", lambda _: None)
    db.init()
    with db.connect() as conn:
        conn.execute("INSERT INTO retailers(id,name,enabled) VALUES('ln','Level Nine',1)")

    class MixedSkiAdapter(Adapter):
        def fetch(self):
            yield RawProduct(retailer_id="ln", external_id="1", url="https://ln.test/1",
                             title="Evolution Fleece Crew Sweatshirt - Women's", price=27.0, category="ski")
            yield RawProduct(retailer_id="ln", external_id="2", url="https://ln.test/2",
                             title="Atomic Bent 100 Skis 2026", price=550.0, category="ski")

    monkeypatch.setattr(crawl, "get_adapter", lambda cfg, fetcher, log: MixedSkiAdapter(cfg, fetcher, log))
    res = crawl.crawl_category({"id": "ln", "url": "https://ln.test", "category": "ski"}, "ski", None)
    assert res["n"] == 1
    with db.connect() as conn:
        titles = [r["title"] for r in conn.execute("SELECT title FROM listings WHERE active=1")]
        assert titles == ["Atomic Bent 100 Skis 2026"]


def test_shopify_keeps_ski_under_ski_and_snowboard_product_type():
    from skideals.adapters.shopify import ShopifyAdapter

    class DummyFetcher:
        pass

    ad = ShopifyAdapter({"id": "alpenglow", "url": "https://alpenglow.test", "category": "ski"}, DummyFetcher(), log=lambda _: None)
    assert ad._keep({"title": "Black Crows Navis Freebird Skis", "product_type": "Ski & Snowboard - Alpine Touring - Skis"}) is True
    assert ad._keep({"title": "Burton Custom Snowboard", "product_type": "Snowboards"}) is False


def test_crawl_one_marks_shared_category_ok_when_moved_into(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "shared.db")
    monkeypatch.setattr(db, "DATA_DIR", tmp_path)
    monkeypatch.setattr(crawl, "_log", lambda _: None)
    db.init()
    with db.connect() as conn:
        conn.execute("INSERT INTO retailers(id,name,enabled) VALUES('sb','Sports Basement',1)")

    class SharedPageAdapter(Adapter):
        def fetch(self):
            yield RawProduct(retailer_id="sb", external_id="h1", url="https://sb.test/h1",
                             title="Smith Vantage Ski Helmet", price=180.0, category=self.category)
            yield RawProduct(retailer_id="sb", external_id="g1", url="https://sb.test/g1",
                             title="Smith I/O Mag Ski Goggles", price=220.0, category=self.category)

    monkeypatch.setattr(crawl, "get_adapter", lambda cfg, fetcher, log: SharedPageAdapter(cfg, fetcher, log))
    cfg = {"id": "sb", "name": "Sports Basement", "url": "https://sb.test",
           "by_category": {"helmet": {}, "goggle": {}}}
    res = crawl.crawl_one(cfg, Fetcher(min_interval=0.0))
    assert res["status"] == "ok"
    cats = {c["cat"]: c for c in res["cats"]}
    assert cats["helmet"]["status"] == "ok"
    assert cats["goggle"]["status"] == "ok"
    assert "并入" in cats["goggle"]["msg"]


def test_coderabbit_validated_fixes():
    import sqlite3
    import tomllib
    from skideals.adapters.schema_org import parse_product_json, _find_next_page
    from skideals.adapters.backcountry import _parse_single_next_product
    from skideals.adapters.corbetts import parse_product as parse_corbetts
    from skideals.discover import to_woocommerce_toml
    from skideals import turso
    from selectolax.lexbor import LexborHTMLParser

    # 1. 缺货尺码的低价不能把有货商品拉低成“在售最低价”
    prod_so = {
        "@type": "Product",
        "name": "Test Skis",
        "offers": [
            {"@type": "Offer", "name": "170", "price": "300", "availability": "https://schema.org/OutOfStock"},
            {"@type": "Offer", "name": "180", "price": "500", "availability": "https://schema.org/InStock"},
        ],
    }
    raw_so = parse_product_json(prod_so, "https://shop.test", "ski")
    assert raw_so is not None and raw_so.price == 500.0 and raw_so.available is True

    raw_bc = _parse_single_next_product({
        "id": "bc1",
        "title": "BC Test Skis",
        "variants": [
            {"size": "170", "price": 300, "inStock": False},
            {"size": "180", "price": 500, "inStock": True},
        ],
    }, "https://bc.test", "ski")
    assert raw_bc is not None and raw_bc.price == 500.0 and raw_bc.available is True

    # 2. _find_next_page 不跳出同域名
    tree = LexborHTMLParser('<link rel="next" href="https://evil.test/p2"><div class="pagination"><a href="/skis?p=2">2</a></div>')
    assert _find_next_page(tree, "https://shop.test/skis", 1) == "https://shop.test/skis?p=2"

    # 3. Corbetts 所有变体都被过滤时不回退到含套装的顶层价格
    assert parse_corbetts({
        "uid": "c1",
        "name": "Armada ARV 96 Skis",
        "url": "/p/arv-96",
        "price": 799.0,
        "child_sku_options": [
            {"id": 1, "option": "Select a Binding", "value": "Ski Only", "price": 599.0, "product_option_id": 1, "option_value_id": 1},
            {"id": 2, "option": "Select a Binding", "value": "Look Pivot", "price": 799.0, "inventory_level": 2, "product_option_id": 1, "option_value_id": 2},
            {"id": 2, "option": "Size", "value": "170", "price": 799.0, "inventory_level": 2, "product_option_id": 2, "option_value_id": 3},
        ],
    }, "ski", "CAD") is None

    # 4. WooCommerce 发现生成的配置必须可被 tomllib 解析
    toml_str = to_woocommerce_toml({"ski": {"collections": ["alpine-skis"], "hints": {}}})
    parsed = tomllib.loads(toml_str)
    assert parsed["retailers"]["categories"]["ski"]["pages"] == [{"category": "alpine-skis"}]

    # 5. Turso ensure_schema 先补列再建索引
    with sqlite3.connect(":memory:") as local, sqlite3.connect(":memory:") as remote:
        local.execute("CREATE TABLE listings (id INTEGER PRIMARY KEY, category TEXT)")
        local.execute("CREATE INDEX ix_listings_cat ON listings(category)")
        local.execute("CREATE TABLE snapshots (id INTEGER PRIMARY KEY)")
        local.execute("CREATE TABLE price_snapshots (id INTEGER PRIMARY KEY)")
        local.execute("CREATE TABLE retailers (id TEXT PRIMARY KEY)")
        local.execute("CREATE TABLE category_status (retailer_id TEXT, category TEXT, PRIMARY KEY(retailer_id, category))")
        local.execute("CREATE TABLE crawl_runs (id INTEGER PRIMARY KEY)")
        local.execute("CREATE TABLE fx_rates (currency TEXT PRIMARY KEY)")
        local.execute("CREATE TABLE japan_models (id INTEGER PRIMARY KEY)")
        local.execute("CREATE TABLE japan_offers (id INTEGER PRIMARY KEY)")
        local.execute("CREATE TABLE alerts (id INTEGER PRIMARY KEY)")
        remote.execute("CREATE TABLE listings (id INTEGER PRIMARY KEY)")
        turso.ensure_schema(remote, local, log=lambda _: None)
        cols = {r[1] for r in remote.execute("PRAGMA table_info(listings)")}
        assert "category" in cols
