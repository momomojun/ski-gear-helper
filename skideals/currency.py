"""集中式多币种识别与价格解析。

解决痛点：
- 部分欧洲/英国/加拿大站点在 JSON-LD、HTML 卡片或接口里以 EUR / GBP / CAD 标价，但此前适配器忽略币种并默认按 USD 入库，
  导致欧/英镑价格被直接当成美元，显得异常便宜。
- 部分欧洲站点使用逗号小数（499,95 €）或点号千分位（1.299,95 €）。
"""
from __future__ import annotations

import re
from typing import Any

SUPPORTED_CURRENCIES = frozenset({"USD", "EUR", "GBP", "CAD", "CHF", "SEK", "NOK", "JPY", "CNY", "AUD"})

_ALIASES = {
    "€": "EUR", "EUR": "EUR",
    "£": "GBP", "GBP": "GBP",
    "US$": "USD", "USD": "USD",
    "C$": "CAD", "CA$": "CAD", "CAD": "CAD",
    "AU$": "AUD", "A$": "AUD", "AUD": "AUD",
    "CHF": "CHF", "FR.": "CHF", "SFR": "CHF",
    "SEK": "SEK",
    "NOK": "NOK",
    "JPY": "JPY", "円": "JPY",
    "CNY": "CNY", "RMB": "CNY", "元": "CNY",
}


def normalize_currency(code: str | None) -> str | None:
    if not code:
        return None
    s = str(code).strip().upper()
    if s in SUPPORTED_CURRENCIES:
        return s
    return _ALIASES.get(s) or _ALIASES.get(str(code).strip())


def parse_money(val: Any, currency_hint: str | None = None) -> float | None:
    """稳健解析价格（兼容 1,299.95 与欧洲格式 1.299,95 / 499,95）。0 或空返回 None。"""
    if val in (None, "", "0", 0, "0.00", "0,00"):
        return None
    if isinstance(val, (int, float)):
        v = round(float(val), 2)
        return v if v > 0 else None

    s = str(val).strip()
    if not s:
        return None
    # 去掉常见货币符号与字母，只留数字、逗号、点、负号
    cleaned = re.sub(r"[^\d.,-]", "", s)
    if not cleaned or cleaned in ("-", ".", ","):
        return None

    # 判断逗号与点号的角色
    has_dot = "." in cleaned
    has_comma = "," in cleaned
    if has_dot and has_comma:
        # 最后出现的分隔符是小数点
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif has_comma:
        # 499,95 或 499,9 → 逗号是小数点；1,299 或 1,299,000 → 逗号是千分位
        if re.search(r",\d{1,2}$", cleaned) and cleaned.count(",") == 1:
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif has_dot:
        # 多个点（1.299.000）→ 点是千分位；欧洲币种下的 1.299（恰好 3 位小数且无其它点）通常是千分位
        if cleaned.count(".") > 1:
            cleaned = cleaned.replace(".", "")
        elif currency_hint in ("EUR", "CHF", "SEK", "NOK") and re.fullmatch(r"-?\d{1,3}\.\d{3}", cleaned):
            cleaned = cleaned.replace(".", "")

    try:
        v = round(float(cleaned), 2)
        return v if v > 0 else None
    except ValueError:
        return None


def detect_currency_from_text(text: str | None) -> str | None:
    """从价格文本中识别明确的非歧义币种符号/代码（裸 '$' 不单独判定 USD/CAD）。"""
    if not text:
        return None
    s = str(text)
    if "€" in s or re.search(r"\bEUR\b", s, re.I):
        return "EUR"
    if "£" in s or re.search(r"\bGBP\b", s, re.I):
        return "GBP"
    if re.search(r"\bCHF\b", s, re.I):
        return "CHF"
    if re.search(r"(?:CA?|CAD)\$|\bCAD\b", s, re.I):
        return "CAD"
    if re.search(r"US\$|\bUSD\b", s, re.I):
        return "USD"
    if re.search(r"(?:AU?|AUD)\$|\bAUD\b", s, re.I):
        return "AUD"
    if re.search(r"\bSEK\b", s, re.I):
        return "SEK"
    if re.search(r"\bNOK\b", s, re.I):
        return "NOK"
    if "円" in s or re.search(r"\bJPY\b", s, re.I):
        return "JPY"
    if re.search(r"\b(?:CNY|RMB)\b", s, re.I):
        return "CNY"
    return None


_HTML_CURRENCY_PATTERNS = (
    # Meta tags & microdata
    re.compile(r'<meta[^>]+(?:property|itemprop)=["\'](?:product:price:currency|og:price:currency|priceCurrency)["\'][^>]+content=["\']([A-Z]{3})["\']', re.I),
    re.compile(r'<meta[^>]+content=["\']([A-Z]{3})["\'][^>]+(?:property|itemprop)=["\'](?:product:price:currency|og:price:currency|priceCurrency)["\']', re.I),
    # Explicit data attributes / JS context (Glisshop, Sport Conrad, Shopify, SFCC, Magento)
    re.compile(r'data-currency-code=["\']([A-Z]{3})["\']', re.I),
    re.compile(r'(?:contextCurrencyIsoCode|currencyIsoCode)\s*[:=]\s*["\']([A-Z]{3})["\']', re.I),
    re.compile(r'Shopify\.currency\s*=\s*\{[^}]*["\']active["\']\s*:\s*["\']([A-Z]{3})["\']', re.I),
    re.compile(r'["\'](?:currencyCode|priceCurrency)["\']\s*:\s*["\']([A-Z]{3})["\']', re.I),
)


def detect_html_currency(html: str | None) -> str | None:
    """从页面 HTML 头部/结构化变量提取明确的页面币种。"""
    if not html:
        return None
    head = html[:120000]
    for rx in _HTML_CURRENCY_PATTERNS:
        m = rx.search(head)
        if m:
            cur = normalize_currency(m.group(1))
            if cur:
                return cur
    return None


def resolve_currency(detected: str | None = None, cfg_currency: str | None = None,
                     override: str | None = None) -> str:
    """按优先级解析最终币种：显式覆盖 > 页面/接口检测到的明确币种 > 零售商配置币种 > USD。"""
    for cand in (override, detected, cfg_currency):
        norm = normalize_currency(cand)
        if norm:
            return norm
    return "USD"
