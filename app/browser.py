"""CDP 接管本机现有 Chrome。

⚠️ 必须复用 browser.contexts[0]（现有默认 context）。绝不能 new_context()
   —— 那是干净上下文，不带用户登录 cookie，接管 9222 就失去全部意义。

playwright driver 与 CDP 连接都做成模块级单例并按需重连：每请求起一次 driver
进程要多花 0.5~1s，调度器批量跑时这笔开销会被放大。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from typing import Any, AsyncIterator, Optional

from playwright.async_api import Page, async_playwright

from app.config import get_settings
from app.errors import BrowserUnavailableError

log = logging.getLogger("crawler_sidecar.browser")

_playwright: Any = None
_browser: Any = None
_semaphore: Optional[asyncio.Semaphore] = None
_connect_lock: Optional[asyncio.Lock] = None


def _pick_context(browser: Any) -> Any:
    """取默认 context。纯函数，便于单测。"""
    contexts = getattr(browser, "contexts", None) or []
    if not contexts:
        raise BrowserUnavailableError(
            "CDP 已连上但没有可用的 browser context —— Chrome 可能刚启动还没开页面"
        )
    return contexts[0]


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(get_settings().max_concurrency)
    return _semaphore


def _get_connect_lock() -> asyncio.Lock:
    global _connect_lock
    if _connect_lock is None:
        _connect_lock = asyncio.Lock()
    return _connect_lock


async def _ensure_browser() -> Any:
    """拿到一个活的 CDP 连接；断了就重连。"""
    global _playwright, _browser
    if _browser is not None and _browser.is_connected():
        return _browser
    s = get_settings()
    async with _get_connect_lock():
        # 双检：等锁期间可能已被别的协程连上
        if _browser is not None and _browser.is_connected():
            return _browser
        if _playwright is None:
            _playwright = await async_playwright().start()
        # 握手会枚举浏览器里所有 target。用户日常那个 Chrome 常开着几十个标签
        # （实测 47 个 target），15s 偶尔不够，pm2 重启后第一次连尤其容易踩到。
        # 所以给足超时并重试一次，而不是直接报「连不上」。
        last: Exception | None = None
        for i in range(2):
            try:
                _browser = await _playwright.chromium.connect_over_cdp(
                    s.cdp_url, timeout=s.cdp_timeout_ms)
                last = None
                break
            except Exception as exc:  # noqa: BLE001
                last = exc
                log.warning("CDP 握手失败(%d/2) %s: %s", i + 1, s.cdp_url,
                            str(exc)[:120])
                await asyncio.sleep(2.0)
        if last is not None:
            raise BrowserUnavailableError(
                f"连不上 CDP {s.cdp_url}（已重试）: {last}") from last
        log.info("已接管 CDP %s", s.cdp_url)
    return _browser


async def polite_sleep() -> None:
    """请求之间的随机间隔，降低被风控概率。"""
    s = get_settings()
    await asyncio.sleep(random.uniform(s.min_sleep, s.max_sleep))


async def goto(page: Page, url: str, *, attempts: int = 2) -> None:
    """带重试的导航。

    实测微博搜索页偶发 30s 内加载不完（页面本身很重），单发失败就让整个采集
    请求失败太脆。这里统一重试一次；仍失败才把异常抛给上层。
    平台代码一律用这个，不要直接 page.goto。
    """
    last: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            await page.goto(url, wait_until="domcontentloaded")
            return
        except Exception as exc:  # noqa: BLE001
            last = exc
            log.warning("导航失败(%d/%d) %s: %s", i + 1, attempts, url[:70],
                        str(exc)[:120])
            if i + 1 < attempts:
                await asyncio.sleep(2.0)
    raise last  # type: ignore[misc]


@contextlib.asynccontextmanager
async def get_page() -> AsyncIterator[Page]:
    """在默认 context 里开一个新标签页，用完即关。并发受 semaphore 限制。"""
    s = get_settings()
    async with _get_semaphore():
        browser = await _ensure_browser()
        ctx = _pick_context(browser)
        page = await ctx.new_page()
        page.set_default_timeout(s.nav_timeout_ms)
        try:
            yield page
        finally:
            with contextlib.suppress(Exception):
                await page.close()
