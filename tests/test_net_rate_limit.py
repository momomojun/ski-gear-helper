"""限流 / 临时错误 / 反爬挑战的区分，以及 Retry-After 冷却。不联网，时钟是假的（sleep 只推进时间）。"""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from skideals import net

URL = "https://shop.test/collections/skis"
OTHER = "https://shop.test/collections/boots"


def resp(status=200, text="<html>商品</html>", headers=None, url=URL):
    h = {"content-type": "text/html; charset=utf-8", **(headers or {})}
    return SimpleNamespace(status_code=status, text=text, content=text.encode(), url=url, headers=h)


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


@pytest.fixture
def env(monkeypatch):
    clock = Clock()
    session = Mock()
    monkeypatch.setattr(net.creq, "Session", Mock(return_value=session))
    monkeypatch.setattr(net.time, "sleep", clock.sleep)
    monkeypatch.setattr(net.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(net.random, "uniform", lambda a, b: 0.0)
    monkeypatch.setattr(net, "is_browser_available", Mock(return_value=True))
    monkeypatch.setattr(net, "fetch_with_browser", Mock(return_value=("<html>商品</html>", {})))
    fetcher = net.Fetcher(min_interval=0, retries=2, rate_limit_budget=60)
    return fetcher, session, clock


# ---------------------------------------------------------------- 分类

def test_classify_response_fixtures():
    assert net.classify_response(resp(429, "Too Many Requests")) == "rate_limited"
    assert net.classify_response(resp(503, "Service Unavailable")) == "transient"
    assert net.classify_response(resp(502, "")) == "transient"
    assert net.classify_response(resp(429, "<title>Just a moment...</title> cf-chl")) == "challenge"
    assert net.classify_response(resp(503, "<div id=px-captcha>")) == "challenge"
    assert net.classify_response(resp(403, "x" * 100)) == "challenge"              # WAF 短拦截页
    assert net.classify_response(resp(403, "x" * 9000)) == "permanent"             # 正常的 403 页面
    assert net.classify_response(resp(404, "not found")) == "permanent"
    assert net.classify_response(resp(200)) == "ok"
    # 响应头里的明确挑战证据（Cloudflare 托管挑战 / AWS WAF），正文再长也算
    assert net.classify_response(resp(403, "x" * 9000, {"cf-mitigated": "challenge"})) == "challenge"
    assert net.classify_response(resp(202, "x" * 9000, {"x-amzn-waf-action": "challenge"})) == "challenge"
    # 短 429 / 短 503 过去会被 looks_blocked 当成“被挡”
    assert not net.looks_blocked(resp(429, ""))
    assert not net.looks_blocked(resp(503, "<html>busy</html>"))


def test_parse_retry_after_seconds_and_http_date():
    assert net.parse_retry_after("120") == 120
    assert net.parse_retry_after(" 1.5 ") == 1.5
    assert net.parse_retry_after("-3") == 0
    assert net.parse_retry_after(None) is None
    assert net.parse_retry_after("soon") is None
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    later = format_datetime(now + timedelta(seconds=45), usegmt=True)    # "Fri, 18 Dec 2026 12:00:45 GMT"
    assert net.parse_retry_after(later, now=now.timestamp()) == pytest.approx(45)
    earlier = format_datetime(now - timedelta(minutes=5), usegmt=True)
    assert net.parse_retry_after(earlier, now=now.timestamp()) == 0


# ---------------------------------------------------------------- Fetcher 行为

def test_short_429_waits_retry_after_without_browser_or_blocked(env):
    fetcher, session, clock = env
    session.get.side_effect = [resp(429, "", {"Retry-After": "7"}), resp(200)]
    assert fetcher.get_html(URL, check_robots=False) == "<html>商品</html>"
    assert 7 in clock.sleeps                                       # 按服务器要求等够 7 秒
    net.fetch_with_browser.assert_not_called()                     # 限流不升级浏览器
    assert fetcher.stats["retry/rate_limited"] == 1 and "challenge" not in fetcher.stats


def test_429_with_challenge_is_blocked(env):
    fetcher, session, _ = env
    fetcher.browser_fallback = False
    session.get.return_value = resp(429, "<title>Just a moment...</title><script src=/cdn-cgi/challenge-platform/x>")
    with pytest.raises(net.BlockedError) as exc:
        fetcher.get(URL, check_robots=False)
    assert exc.value.status == 429 and session.get.call_count == 1   # 挑战不重试
    assert fetcher.stats["challenge"] == 1


def test_short_503_is_transient_and_retried(env):
    fetcher, session, clock = env
    session.get.side_effect = [resp(503, "busy"), resp(503, ""), resp(200)]
    assert fetcher.get(URL, check_robots=False).status_code == 200
    net.fetch_with_browser.assert_not_called()
    assert fetcher.stats["retry/transient"] == 2
    assert clock.sleeps == [2.5, 5.0]                              # 指数退避（抖动在测试里为 0）


def test_503_exhausted_raises_fetch_error_not_blocked(env):
    fetcher, session, _ = env
    session.get.return_value = resp(503, "")
    with pytest.raises(net.FetchError) as exc:
        fetcher.get(URL, check_robots=False)
    assert not isinstance(exc.value, net.BlockedError) and exc.value.status == 503
    assert session.get.call_count == 3 and fetcher.stats["gave_up/transient"] == 1


def test_http_date_retry_after_sets_host_cooldown(env, monkeypatch):
    fetcher, session, clock = env
    now = datetime(2026, 12, 18, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(net, "datetime", Mock(now=Mock(return_value=now)))
    date = format_datetime(now + timedelta(seconds=30), usegmt=True)
    session.get.side_effect = [resp(429, "slow down", {"retry-after": date}), resp(200), resp(200, url=OTHER)]
    fetcher.get(URL, check_robots=False)
    assert clock.sleeps[0] == pytest.approx(30)
    fetcher.get(OTHER, check_robots=False)                          # 冷却已结束，同域名其他地址不再等待
    assert len(clock.sleeps) == 1


def test_retry_after_beyond_budget_raises_rate_limited_and_stops_host(env):
    fetcher, session, clock = env
    session.get.return_value = resp(429, "", {"Retry-After": "3600"})
    with pytest.raises(net.RateLimitedError) as exc:
        fetcher.get(URL, check_robots=False)
    assert exc.value.retry_after == 3600 and not isinstance(exc.value, net.BlockedError)
    assert session.get.call_count == 1 and clock.sleeps == []      # 不缩短服务器要求的等待后硬着头皮重试
    # 冷却期内同域名的其他请求直接放弃，不再发请求
    with pytest.raises(net.RateLimitedError):
        fetcher.get(OTHER, check_robots=False)
    assert session.get.call_count == 1
    assert fetcher.stats["gave_up/rate_limited"] == 2


def test_cumulative_budget_exhausted_across_requests(env):
    fetcher, session, clock = env
    fetcher.retries = 5
    session.get.return_value = resp(429, "", {"Retry-After": "25"})
    with pytest.raises(net.RateLimitedError):
        fetcher.get(URL, check_robots=False)
    assert sum(clock.sleeps) == 50                                  # 预算 60 秒：等了两次 25 秒，第三次超出
    assert session.get.call_count == 3


def test_challenge_still_uses_browser_fallback(env):
    fetcher, session, _ = env
    session.get.return_value = resp(403, "cf-chl challenge")
    assert fetcher.get_html(URL, check_robots=False) == "<html>商品</html>"
    net.fetch_with_browser.assert_called_once()


def test_crawl_marks_rate_limited_category_partial(monkeypatch):
    from skideals import crawl

    class Adapter:
        fetch_errors: list = []
        complete = True

        def fetch(self):
            raise net.RateLimitedError(URL, 429, "限流，Retry-After 3600s，超出本轮等待预算", retry_after=3600)
            yield

    writes = []
    monkeypatch.setattr(crawl, "get_adapter", lambda cfg, f, log: Adapter())
    monkeypatch.setattr(crawl, "_write", lambda rid, cat, items, started, complete: writes.append(complete) or 0)
    monkeypatch.setattr(crawl.db, "connect", Mock(side_effect=crawl.sqlite3.OperationalError))
    monkeypatch.setattr(crawl, "_log", lambda *_: None)
    r = crawl.crawl_category({"id": "shop"}, "ski", Mock())
    assert r["status"] == "partial" and "限流" in r["msg"] and "保留原状态" in r["msg"]
    assert writes == [False]                                        # 不完整写入：不下架旧商品
