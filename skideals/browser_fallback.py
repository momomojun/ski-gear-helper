"""真实浏览器回退模块（用于在遭遇强反爬、JS 挑战页时按需接管）。

设计原则：
1. 默认常规 HTTP（curl_cffi）优先，兼顾极高速度和低资源消耗；
2. 仅在页面返回反爬拦截时作为降级手段按需调用；
3. 使用专用单线程管理持久化 Chromium 实例（Playwright sync API 绑定线程），每次请求独立 incognito context，避免反复启停进程；
4. 若未安装 playwright 或未下载 Chromium 内核，平稳降级并缓存状态，不影响主流程；
5. 不求解或绕过任何交互式验证码/人机验证（如 Turnstile/reCAPTCHA），仍被挑战时由上层标记为 blocked。
"""
from __future__ import annotations

import logging
import queue
import threading
from concurrent.futures import Future
from pathlib import Path

logger = logging.getLogger(__name__)

_PLAYWRIGHT_AVAILABLE: bool | None = None
_WORKER_LOCK = threading.Lock()
_TASK_QUEUE: queue.Queue | None = None


def is_browser_available() -> bool:
    """检查环境中是否安装了 playwright（纯内存检查，不启动子进程）。"""
    global _PLAYWRIGHT_AVAILABLE
    if _PLAYWRIGHT_AVAILABLE is None:
        import importlib.util
        _PLAYWRIGHT_AVAILABLE = importlib.util.find_spec("playwright") is not None
    return _PLAYWRIGHT_AVAILABLE


def _browser_worker(q: queue.Queue) -> None:
    from playwright.sync_api import sync_playwright

    pw = None
    browser = None

    def ensure_browser():
        nonlocal pw, browser
        if browser is not None and browser.is_connected():
            return browser
        if pw is None:
            pw = sync_playwright().start()
        browser = pw.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
        )
        return browser

    while True:
        item = q.get()
        if item is None:
            break
        url, timeout, wait_selector, fut = item
        context = None
        try:
            br = ensure_browser()
            context = br.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                locale="en-US",
                viewport={"width": 1440, "height": 900},
            )
            page = context.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            if wait_selector:
                try:
                    page.wait_for_selector(wait_selector, timeout=8000)
                except Exception:
                    pass
            else:
                # 若是短暂 JS 重定向页（如 5 秒盾自动跳转），最多被动等待约 4 秒看是否自动进入目标页
                for _ in range(4):
                    title = (page.title() or "").lower()
                    if "just a moment" not in title and "attention required" not in title:
                        break
                    page.wait_for_timeout(1000)
                else:
                    page.wait_for_timeout(500)
            content = page.content()
            cookies = {c["name"]: c["value"] for c in context.cookies()}
            fut.set_result((content, cookies))
        except Exception as e:
            # 若浏览器崩溃则下次重建
            if browser is not None and not browser.is_connected():
                try:
                    browser.close()
                except Exception:
                    pass
                browser = None
            fut.set_exception(e)
        finally:
            if context is not None:
                try:
                    context.close()
                except Exception:
                    pass


def _get_queue() -> queue.Queue:
    global _TASK_QUEUE
    with _WORKER_LOCK:
        if _TASK_QUEUE is None:
            _TASK_QUEUE = queue.Queue()
            t = threading.Thread(target=_browser_worker, args=(_TASK_QUEUE,), daemon=True, name="skideals-browser")
            t.start()
        return _TASK_QUEUE


def fetch_with_browser(url: str, timeout: float = 30.0, wait_selector: str | None = None) -> tuple[str, dict[str, str]]:
    """使用 Playwright 真实浏览器加载页面。返回 (html_content, cookies_dict)。"""
    global _PLAYWRIGHT_AVAILABLE
    if not is_browser_available():
        raise RuntimeError("Playwright 或 Chromium 未安装。请执行: pip install playwright && playwright install chromium")
    fut: Future = Future()
    _get_queue().put((url, timeout, wait_selector, fut))
    try:
        return fut.result(timeout=timeout + 15.0)
    except Exception as e:
        if "Executable doesn't exist" in str(e) or "playwright install" in str(e).lower():
            _PLAYWRIGHT_AVAILABLE = False
        raise
