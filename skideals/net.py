"""礼貌的 HTTP 抓取器。

- 使用 curl_cffi 模拟 Chrome 的 TLS 指纹（很多网站会拒绝 python-requests 这类“机器人指纹”）
- 同一个域名的请求串行执行，并保证最小间隔（默认 1.5 秒）——不给别人的网站添麻烦
- 遵守 robots.txt（支持 Google 风格的 * 和 $ 通配符；Python 自带的 robotparser 不支持通配符）
- 响应分成四类（classify_response）：challenge（反爬挑战）/ rate_limited（429 限流）/ transient（临时 5xx）/ permanent。
  只有 challenge 才算“被挡”（BlockedError，可能触发浏览器回退和熔断）；没有挑战证据的 429 / 5xx 不算被挡。
- 429 / 503 读 Retry-After（秒数或 HTTP 日期），给这个域名设冷却时间；本轮累计等待超出预算就抛 RateLimitedError，
  调度器记为 partial，绝不缩短服务器要求的等待时间后继续请求
"""
from __future__ import annotations

import random
import re
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode, urlsplit

from curl_cffi import requests as creq

from .browser_fallback import fetch_with_browser, is_browser_available

# 默认全局请求头：仅保留跨语言与区域偏好，避免在会话层写死静态 Chrome 版本或请求模式，
# 从而让 curl_cffi(impersonate="chrome") 能够根据其 TLS 指纹自动生成完全一致的 Sec-Ch-Ua 等头部
DEFAULT_HEADERS = {
    "Accept-Language": "en-US,en;q=0.9,ja;q=0.8,zh-CN;q=0.7",
}


class FetchError(Exception):
    def __init__(self, url: str, status: int | None = None, msg: str = ""):
        super().__init__(" ".join(str(x) for x in (status, msg, url) if x))
        self.url, self.status, self.msg = url, status, msg


class BlockedError(FetchError):
    """被网站的反爬系统拦截（验证码 / 挑战页）。"""


class RateLimitedError(FetchError):
    """429 限流（不是反爬拦截）：网站要求的冷却时间超出本轮等待预算，这一轮先不再请求这个域名。"""

    def __init__(self, url: str, status: int | None = 429, msg: str = "", retry_after: float | None = None):
        super().__init__(url, status, msg or "rate limited")
        self.retry_after = retry_after


class RobotsDisallowed(FetchError):
    """robots.txt 不允许抓取这个地址。"""


class Robots:
    """只解析 `User-agent: *` 组；最长匹配规则胜出，长度相同时 Allow 优先。"""

    def __init__(self, text: str):
        groups: list[tuple[list[str], list[tuple[bool, str]], float | None]] = []
        agents: list[str] = []
        rules: list[tuple[bool, str]] = []
        delay: float | None = None
        seen_rule = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, val = (x.strip() for x in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if seen_rule:
                    groups.append((agents, rules, delay))
                    agents, rules, delay, seen_rule = [], [], None, False
                agents.append(val.lower())
            elif key in ("allow", "disallow"):
                seen_rule = True
                if val:
                    rules.append((key == "allow", val))
            elif key == "crawl-delay":
                seen_rule = True
                try:
                    delay = min(float(val), 30.0)  # 上限 30 秒，防止离谱的值
                except ValueError:
                    pass
        groups.append((agents, rules, delay))
        star = [r for ags, rs, _ in groups if "*" in ags for r in rs]
        self.rules = [(allow, len(p), self._compile(p)) for allow, p in star]
        # 网站要求的最小请求间隔（Crawl-delay），抓取器会遵守
        self.crawl_delay = max((d for ags, _, d in groups if "*" in ags and d), default=None)

    @staticmethod
    def _compile(pattern: str) -> re.Pattern:
        anchored = pattern.endswith("$")
        if anchored:
            pattern = pattern[:-1]
        rx = "".join(".*" if ch == "*" else re.escape(ch) for ch in pattern)
        return re.compile(rx + ("$" if anchored else ""))

    def allowed(self, path: str) -> bool:
        best: tuple[int, bool] | None = None
        for allow, length, rx in self.rules:
            if rx.match(path) and (best is None or length > best[0] or (length == best[0] and allow)):
                best = (length, allow)
        return True if best is None else best[1]


_BLOCK_MARKERS = ("just a moment", "cf-chl", "challenge-platform", "cf-turnstile", "px-captcha", "captcha-delivery",
                  "are you a robot", "verify you are human", "access denied", "request unsuccessful", "京东验证",
                  "risk_handler", "enable javascript and cookies to continue", "attention required! | cloudflare")


# 有的反爬系统返回 HTTP 200 的挑战页 / 假页面（包括浏览器回退拿到的未通过挑战页）：
# Patagonia “Hang Tight! Routing to checkout…”、Sierra /securityfailover/、Kjus 的 Akamai bm-verify 算力挑战、
# Nordstrom 的 F5 脚本页、Dick's 的 Akamai 行为挑战、PerimeterX 的 PX-Show 页、Cloudflare 200 挑战页
_BLOCK_200_MARKERS = ("botfailoveroriginal_files", "/securityfailover/", "bm-verify", "/_sec/verify", "istlwashere",
                      "sec-if-cpt-container", "px-show", "access to this page has been denied", "px-captcha",
                      "<title>just a moment", "challenge-platform", "cf-chl-", "cf-turnstile",
                      "enable javascript and cookies to continue", "attention required! | cloudflare")


_BLOCK_URL_MARKERS = ("risk_handler", "/captcha", "validate.perfdrive", "securityfailover", "PX-Show")
_TRANSIENT = (500, 502, 503, 504)
# 这些状态码的正文里出现挑战标记才算挑战；202/403/405 另外把“很短的正文”也当挑战（WAF 拦截页的典型特征）
_MARKER_STATUSES = (202, 403, 405, 429) + _TRANSIENT


def _header(resp, name: str) -> str:
    headers = getattr(resp, "headers", None) or {}
    try:
        val = headers.get(name)
        if val is None:
            val = next((v for k, v in headers.items() if str(k).lower() == name), None)
    except AttributeError:
        val = None
    return str(val or "")


def challenge_header(resp) -> str | None:
    """响应头里明确的挑战证据：Cloudflare `cf-mitigated: challenge`、AWS WAF `x-amzn-waf-action: challenge/captcha`。"""
    if _header(resp, "cf-mitigated").lower() == "challenge":
        return "cloudflare"
    if _header(resp, "x-amzn-waf-action").lower() in ("challenge", "captcha"):
        return "aws-waf"
    return None


def classify_response(resp) -> str:
    """ok / challenge / rate_limited / transient / permanent。

    challenge 需要明确证据（挑战页 URL、挑战响应头、正文标记，或 202/403/405 的短正文）；
    429 和 5xx 没有这些证据时只是限流 / 临时错误，不能当成“被挡”。"""
    status = resp.status_code
    if any(m in str(resp.url) for m in _BLOCK_URL_MARKERS) or challenge_header(resp):
        return "challenge"
    head = (resp.text or "")[:30000].lower()
    if status == 200:
        return "challenge" if any(m in head for m in _BLOCK_200_MARKERS) else "ok"
    if status in _MARKER_STATUSES and any(m in head for m in _BLOCK_MARKERS + _BLOCK_200_MARKERS):
        return "challenge"
    if status == 429:
        return "rate_limited"
    if status in _TRANSIENT:
        return "transient"
    if status in (202, 403, 405) and len(head) < 6000:
        return "challenge"
    return "permanent" if status >= 400 else "ok"


def looks_blocked(resp) -> bool:
    return classify_response(resp) == "challenge"


def parse_retry_after(value, now: float | None = None) -> float | None:
    """Retry-After → 秒数。支持整数/小数秒和 HTTP 日期（RFC 9110）；过去的日期 → 0；无法解析 → None。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    ref = now if now is not None else datetime.now(timezone.utc).timestamp()
    return max(0.0, when.timestamp() - ref)


def decode_html(resp) -> str:
    """正确解码日文等非 UTF-8 页面（价格.com 用 Shift_JIS）。"""
    raw = resp.content
    enc = None
    ctype = resp.headers.get("content-type", "")
    m = re.search(r"charset=([\w-]+)", ctype, re.I)
    if m:
        enc = m.group(1)
    else:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", raw[:4000], re.I)
        if m:
            enc = m.group(1).decode()
    if enc and enc.lower() in ("shift_jis", "shift-jis", "sjis", "x-sjis", "windows-31j"):
        enc = "cp932"
    try:
        return raw.decode(enc or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


class _BrowserResp:
    def __init__(self, text, u):
        self.text = text
        self.content = text.encode("utf-8")
        self.status_code = 200
        self.url = u
        self.headers = {"content-type": "text/html; charset=utf-8"}

    def json(self):
        import json
        txt = self.text.strip()
        if txt.startswith("<"):
            from selectolax.lexbor import LexborHTMLParser
            pre = LexborHTMLParser(txt).css_first("pre")
            if pre is not None:
                txt = pre.text()
        return json.loads(txt)


_SEARCH_API_HOSTS = ("ac.cnstrc.com", "searchspring.io", "algolia.net", "algolianet.com")


class Fetcher:
    def __init__(self, min_interval: float = 1.2, timeout: float = 25, retries: int = 2,
                 respect_robots: bool = True, headers: dict | None = None,
                 browser_fallback: bool = True, rate_limit_budget: float = 90.0):
        self.min_interval = min_interval
        self.timeout = timeout
        self.retries = retries
        self.respect_robots = respect_robots
        self.headers = {**DEFAULT_HEADERS, **(headers or {})}
        self.browser_fallback = browser_fallback
        self._hosts: dict[str, dict] = {}
        self._lock = threading.Lock()
        self.request_count = 0
        # 每个域名本轮最多为限流 / Retry-After 等待多少秒；超出就抛 RateLimitedError（调度器记 partial）
        self.rate_limit_budget = rate_limit_budget
        # 按原因统计重试和放弃次数（"retry/rate_limited"、"gave_up/transient"、"challenge" …）
        self.stats: Counter = Counter()

    def _count(self, key: str) -> None:
        with self._lock:
            self.stats[key] += 1

    @staticmethod
    def _backoff(attempt: int) -> float:
        return 2 ** attempt * 2.5 + random.uniform(0.3, 1.0)

    def _state(self, host: str) -> dict:
        with self._lock:
            st = self._hosts.get(host)
            if st is None:
                st = {"lock": threading.Lock(), "last": 0.0, "robots": None, "cache": {},
                      "browser_blocked": False, "next_allowed": 0.0, "rl_waited": 0.0,
                      "session": creq.Session(impersonate="chrome", headers=self.headers)}
                self._hosts[host] = st
            return st

    @staticmethod
    def _host_key(host_or_url: str) -> str:
        return urlsplit(host_or_url).netloc if "://" in host_or_url else host_or_url

    def cache_get(self, host_or_url: str, key: str, default=None):
        st = self._state(self._host_key(host_or_url))
        return st["cache"].get(key, default)

    def cache_set(self, host_or_url: str, key: str, value) -> None:
        st = self._state(self._host_key(host_or_url))
        st["cache"][key] = value

    def _robots(self, scheme: str, host: str, st: dict) -> Robots:
        """robots.txt：200 → 按规则；404 等 → 没有限制；5xx → 全部禁止（RFC 9309）；
        当 robots.txt 被 WAF 单独拦截（如 403、202 等）时，按 RFC 规范不视为全局阻断，
        采用保守的抓取间隔（≥2.5s）允许后续页面请求正常尝试，由页面本身的响应判断是否真正被阻断。"""
        if st["robots"] is None:
            try:
                r = st["session"].get(f"{scheme}://{host}/robots.txt", timeout=self.timeout)
                if looks_blocked(r) or r.status_code in (202, 401, 403, 429):
                    # robots.txt 访问被 WAF 单独拦截或 403：不作为整站阻断，采用宽容模式 + 安全间隔
                    st["robots"] = Robots("")
                    st["robots"].crawl_delay = max(self.min_interval, 2.5)
                elif r.status_code >= 500:
                    st["robots"] = Robots("User-agent: *\nDisallow: /")
                else:
                    st["robots"] = Robots(r.text if r.status_code == 200 else "")
            except Exception:
                st["robots"] = Robots("")
            st["last"] = time.monotonic()
        return st["robots"]

    def get(self, url: str, *, params: dict | None = None, headers: dict | None = None,
            check_robots: bool = True, allow_redirects: bool = True, min_interval: float | None = None):
        if params:
            url = url + ("&" if "?" in url else "?") + urlencode(params)
        parts = urlsplit(url)
        st = self._state(parts.netloc)

        # 构建与请求类型匹配的真实浏览器上下文请求头（API 与普通 HTML 页面严格区分，避免被 Akamai/Cloudflare 识别特征冲突）
        req_headers = dict(headers or {})
        accept = req_headers.get("Accept", "").lower()
        is_json = "application/json" in accept or "json" in accept
        if is_json:
            req_headers.setdefault("Sec-Fetch-Dest", "empty")
            req_headers.setdefault("Sec-Fetch-Mode", "cors")
            req_headers.setdefault("Sec-Fetch-Site", "same-origin")
            req_headers.pop("Upgrade-Insecure-Requests", None)
        else:
            req_headers.setdefault("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8")
            req_headers.setdefault("Upgrade-Insecure-Requests", "1")
            req_headers.setdefault("Sec-Fetch-Dest", "document")
            req_headers.setdefault("Sec-Fetch-Mode", "navigate")
            req_headers.setdefault("Sec-Fetch-Site", "none")
            req_headers.setdefault("Sec-Fetch-User", "?1")

        with st["lock"]:
            robots = None
            if check_robots and self.respect_robots:
                robots = self._robots(parts.scheme, parts.netloc, st)
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                if not robots.allowed(path):
                    raise RobotsDisallowed(url, msg="robots.txt disallows")
            if min_interval is not None:
                interval = min_interval
            elif any(parts.netloc.endswith(h) for h in _SEARCH_API_HOSTS):
                interval = min(self.min_interval, 0.35)
            elif is_json:
                interval = min(self.min_interval, 0.7)
            else:
                interval = self.min_interval
            if robots is not None and robots.crawl_delay:
                interval = max(interval, robots.crawl_delay)
            for attempt in range(self.retries + 1):
                # 域名冷却（上一次 429 / 503 的 Retry-After）：等够服务器要求的时间；超出本轮预算就不再请求
                cool = st["next_allowed"] - time.monotonic()
                if cool > 0:
                    if st["rl_waited"] + cool > self.rate_limit_budget:
                        self._count("gave_up/rate_limited")
                        raise RateLimitedError(url, 429, f"域名冷却中，还需 {cool:.0f}s，超出本轮等待预算", retry_after=cool)
                    st["rl_waited"] += cool
                    time.sleep(cool)
                wait = interval - (time.monotonic() - st["last"])
                if wait > 0:
                    time.sleep(wait + random.uniform(0.05, 0.25))
                try:
                    resp = st["session"].get(url, headers=req_headers, timeout=self.timeout,
                                             allow_redirects=allow_redirects)
                except Exception as e:  # 网络错误
                    st["last"] = time.monotonic()
                    if attempt >= self.retries:
                        self._count("gave_up/network")
                        raise FetchError(url, None, str(e)[:160]) from e
                    self._count("retry/network")
                    time.sleep(self._backoff(attempt))
                    continue
                st["last"] = time.monotonic()
                self.request_count += 1
                kind = classify_response(resp)
                if kind == "challenge":
                    self._count("challenge")
                    browser = self._browser_retry(url, parts.netloc, st)
                    if browser is not None:
                        return browser
                    raise BlockedError(url, resp.status_code, "anti-bot challenge")
                if kind in ("rate_limited", "transient"):
                    retry_after = parse_retry_after(_header(resp, "retry-after"))
                    delay = retry_after if retry_after is not None else self._backoff(attempt)
                    if kind == "rate_limited" or retry_after is not None:
                        # 限流（或 503 带 Retry-After）：整个域名进入冷却，下一次请求（包括其他 URL）先等够
                        st["next_allowed"] = max(st["next_allowed"], time.monotonic() + delay)
                    over_budget = st["rl_waited"] + delay > self.rate_limit_budget
                    if attempt >= self.retries or (over_budget and st["next_allowed"] > time.monotonic()):
                        self._count(f"gave_up/{kind}")
                        if kind == "rate_limited":
                            why = "超出本轮等待预算" if over_budget else "重试次数用完"
                            raise RateLimitedError(url, 429, f"限流，Retry-After {delay:.0f}s，{why}", retry_after=delay)
                        raise FetchError(url, resp.status_code, "临时错误，重试后仍失败" if not over_budget
                                         else f"Retry-After {delay:.0f}s 超出本轮等待预算")
                    self._count(f"retry/{kind}")
                    if st["next_allowed"] <= time.monotonic():   # 没有设冷却：直接退避
                        time.sleep(delay)
                    continue
                if resp.status_code >= 400:
                    raise FetchError(url, resp.status_code)
                return resp
        raise FetchError(url, None, "unreachable")

    def _browser_retry(self, url: str, host: str, st: dict):
        """只有明确的反爬挑战才会走到这里；限流 / 临时错误不会升级到浏览器。"""
        if not (self.browser_fallback and not st["browser_blocked"] and is_browser_available()):
            return None
        try:
            b_html, b_cookies = fetch_with_browser(url, timeout=self.timeout)
            for ck_k, ck_v in b_cookies.items():
                st["session"].cookies.set(ck_k, ck_v, domain=host)
            candidate = _BrowserResp(b_html, url)
            if not looks_blocked(candidate):
                return candidate
        except Exception:
            pass
        st["browser_blocked"] = True
        return None

    def get_json(self, url: str, **kw):
        headers = {"Accept": "application/json, text/plain, */*", **(kw.pop("headers", None) or {})}
        return self.get(url, headers=headers, **kw).json()

    def get_html(self, url: str, **kw) -> str:
        return decode_html(self.get(url, **kw))
