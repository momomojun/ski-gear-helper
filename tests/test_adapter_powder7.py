import json

import pytest

from skideals.adapters.powder7 import parse_catalogue, parse_detail, product_link, Powder7Adapter


RECORD = {'id': '123', 'size': '170', 'p': 749, 'po': '900', 'b': 'Atomic',
          't10': 'New Atomic', 't11': 'Bent Skis', 'nu': 'New', 't2': '17',
          'ms': '<a href="https://www.powder7.com/item/for-sale">170</a>'}
DETAIL = '''<h1>New Atomic Bent Skis 170cm</h1><input id="item_id" value="123">
<meta itemprop="price" content="749.99"><meta itemprop="priceCurrency" content="USD">
<link itemprop="availability" href="https://schema.org/InStock">'''


def test_catalogue_is_data_not_executable_code():
    assert parse_catalogue('var Movies = ' + json.dumps([RECORD]) + ';') == [RECORD]
    with pytest.raises(ValueError):
        parse_catalogue('var Movies = []; doSomething()')


def test_price_comes_from_detail_not_rounded_catalogue():
    p = parse_detail(DETAIL, RECORD, 'https://www.powder7.com/item/for-sale', 'ski')
    assert p.price == 749.99 and p.price != RECORD['p']
    assert p.sizes[0].price == 749.99 and p.sizes[0].cm == 170
    assert p.compare_at == 900 and p.available and p.condition_hint == 'new'


def test_unknown_stock_and_wrong_identity_do_not_inherit_size_claims():
    p = parse_detail(DETAIL.replace('InStock', 'PreOrder'), RECORD, 'https://www.powder7.com/item/for-sale', 'ski')
    assert p.available is None and not p.sizes
    p = parse_detail(DETAIL.replace('value="123"', 'value="456"'), RECORD, 'https://www.powder7.com/item/for-sale', 'ski')
    assert p.compare_at is None and not p.sizes


def test_mismatched_size_link_and_foreign_link_are_rejected():
    assert product_link({**RECORD, 'size': '180'}, 'https://www.powder7.com') is None
    assert product_link({**RECORD, 'ms': RECORD['ms'].replace('www.powder7.com', 'other.test')}, 'https://www.powder7.com') is None


def test_missing_exact_price_is_not_replaced_by_catalogue_price():
    with pytest.raises(ValueError):
        parse_detail(DETAIL.replace('itemprop="price"', 'itemprop="other"'), RECORD, 'https://www.powder7.com/item/for-sale', 'ski')


def test_fetch_budget_and_duplicate_feed():
    class F:
        calls = []
        def get_html(self, url):
            self.calls.append(url)
            if url.endswith('/all-skis'):
                return '<script src="/sale-skis/filter/data/p.json"></script><script src="https://www.powder7.com/sale-skis/filter/data/p.json"></script>'
            if url.endswith('.json'):
                return 'var Movies = ' + json.dumps([RECORD, {**RECORD, 'ms': RECORD['ms'].replace('/item/', '/item2/')}])
            return DETAIL
    f = F()
    a = Powder7Adapter({'id': 'powder7', 'url': 'https://www.powder7.com', 'pages': ['/all-skis'], 'max_detail_pages': 1}, f, log=lambda _: None)
    assert len(list(a.fetch())) == 1
    assert len(f.calls) == 3 and not a.complete


def test_model_page_without_selected_sku_uses_each_offer_price_and_size():
    source = '<h1>Marker Griffon Ski Bindings</h1><input id="item_id" value="">'
    for size, price, stock in [('90mm', 200, 'InStock'), ('100mm', 180, 'InStock'), ('110mm', 100, 'OutOfStock')]:
        source += f'''<div itemprop="offers" itemscope><meta itemprop="size" content="{size}">
        <meta itemprop="price" content="{price}"><meta itemprop="priceCurrency" content="USD">
        <link itemprop="availability" href="https://schema.org/{stock}"></div>'''
    p = parse_detail(source, RECORD, 'https://www.powder7.com/Marker-Griffon/sale', 'binding')
    assert p.external_id == 'model:/Marker-Griffon/sale'
    assert p.price == 180 and p.available and p.compare_at is None
    assert len(p.sizes) == 3 and p.sizes[2].available is False
