"""Powder7: use the public catalogue for discovery, product microdata for exact prices.

The catalogue's `p` field drops cents. Never persist it as a verified offer.
"""
import json
import re
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser

from .base import Adapter, RawProduct, SizeOption, parse_cm, to_float


def parse_catalogue(source):
    match = re.match(r'\s*var\s+Movies\s*=\s*', source)
    if not match:
        raise ValueError('Powder7 catalogue wrapper changed')
    records, end = json.JSONDecoder().raw_decode(source[match.end():])
    tail = source[match.end() + end:].strip()
    if not isinstance(records, list) or tail not in ('', ';'):
        raise ValueError('Unexpected Powder7 catalogue content')
    return records


def product_link(record, base_url):
    tree = LexborHTMLParser(record.get('ms') or '')
    links = tree.css('a[href]')
    size = str(record.get('size', '')).strip()
    selected = next((a for a in links if a.text(strip=True) == size), None)
    # Don't attach one size's stock/price to a different size's page.
    if links and selected is None:
        return None
    href = selected.attributes['href'] if selected is not None else record.get('url')
    if not href:
        return None
    url = urljoin(base_url + '/', href)
    return url if urlsplit(url).netloc == urlsplit(base_url).netloc else None


def parse_detail(source, record, url, category):
    tree = LexborHTMLParser(source)
    def prop(name, scope=tree):
        node = scope.css_first(f'[itemprop="{name}"]')
        return (node.attributes.get('content') or node.attributes.get('href') or node.text(strip=True)) if node is not None else None
    price = to_float(prop('price'))
    currency = prop('priceCurrency')
    title_node = tree.css_first('h1')
    id_node = tree.css_first('#item_id')
    if price is None or currency != 'USD' or title_node is None:
        raise ValueError('Powder7 product missing exact price/currency/title/id')
    model_page = urlsplit(url).path.rstrip('/').endswith('/sale')
    pid = ('model:' + urlsplit(url).path.rstrip('/')) if model_page else id_node.attributes.get('value') if id_node is not None else None
    if not pid:
        raise ValueError('Powder7 product id missing')
    stock = (prop('availability') or '').rsplit('/', 1)[-1]
    available = True if stock in ('InStock', 'LimitedAvailability') else False if stock in ('OutOfStock', 'SoldOut') else None
    title = title_node.text(strip=True)
    same_item = str(record.get('id')) == pid
    original = to_float(record.get('po')) if same_item else None
    size = str(record.get('size') or '').strip()
    sizes = []
    if model_page:
        offer_prices = []
        for offer in tree.css('[itemprop="offers"][itemscope]'):
            p = to_float(prop('price', offer))
            state = (prop('availability', offer) or '').rsplit('/', 1)[-1]
            if p is None or prop('priceCurrency', offer) != 'USD' or state not in ('InStock', 'LimitedAvailability', 'OutOfStock', 'SoldOut'):
                continue
            in_stock = state in ('InStock', 'LimitedAvailability')
            offer_prices.append((p, in_stock))
            label = prop('size', offer)
            if label:
                sizes.append(SizeOption(label, cm=parse_cm(label) if category in ('ski', 'pole') else None,
                                        price=p, available=in_stock, color=prop('color', offer), url=url))
        if not offer_prices:
            raise ValueError('Powder7 model page has no verifiable offers')
        available = any(stock for _, stock in offer_prices)
        price = min(p for p, stock in offer_prices if stock or not available)
    elif same_item and size and available is not None:
        sizes = [SizeOption(size, cm=parse_cm(size) if category in ('ski', 'pole') else None,
                            available=available, price=price, url=url)]
    brand = tree.css_first('[itemprop="brand"] [itemprop="name"]')
    return RawProduct(retailer_id='powder7', external_id=pid, url=url, title=title, price=price,
                      compare_at=original if original and original > price else None, currency=currency,
                      available=available, sizes=sizes, category=category,
                      vendor=(brand.attributes.get('content') or brand.text(strip=True)) if brand is not None else record.get('b'),
                      image=prop('image'), body_text=prop('description'),
                      condition_hint='demo' if 'demo' in title.lower() or 'used' in title.lower() else 'new' if 'new' in title.lower() else None)


class Powder7Adapter(Adapter):
    def fetch(self):
        self.mark_incomplete('按预算核验商品详情；目录整数价格不直接入库')
        seen_feeds, seen_links = set(), set()
        remaining = int(self.cfg.get('max_detail_pages', 30))
        for path in self.cfg.get('pages', []):
            try:
                page_url = urljoin(self.base_url, path)
                source = self.fetcher.get_html(page_url)
                tree = LexborHTMLParser(source)
                feeds = {urljoin(page_url, e.attributes['src']) for e in tree.css('script[src]')
                         if '/sale-skis/filter/data/' in e.attributes['src']}
                feeds = {u for u in feeds if urlsplit(u).netloc == urlsplit(self.base_url).netloc}
                if not feeds:
                    raise ValueError('Powder7 catalogue script missing')
                for feed in sorted(feeds - seen_feeds):
                    seen_feeds.add(feed)
                    records = parse_catalogue(self.fetcher.get_html(feed))
                    # Discounted new products first; then discounted demos and regular prices.
                    records.sort(key=lambda p: (not bool(to_float(p.get('t2'))), str(p.get('nu')).lower() != 'new'))
                    self.log(f'[{self.rid}/{self.category}] 公开目录 {len(records)} 条；详情预算剩余 {remaining}')
                    for record in records:
                        title = ' '.join(str(record.get(k) or '') for k in ('t10', 't11', 't12', 't13'))
                        if not self.wanted(title):
                            continue
                        link = product_link(record, self.base_url)
                        if not link or link in seen_links:
                            continue
                        if remaining <= 0:
                            return
                        remaining -= 1
                        seen_links.add(link)
                        try:
                            raw = parse_detail(self.fetcher.get_html(link), record, link, self.category)
                            if self.wanted(raw.title):
                                yield raw
                        except Exception as e:
                            self.record_fetch_error(e)
            except Exception as e:
                self.record_fetch_error(e)
