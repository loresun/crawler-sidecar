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
import os
import random
import time
import urllib.request
from typing import Any, AsyncIterator, Optional

from playwright.async_api import Page, async_playwright

from app.config import get_settings
from app.errors import BrowserUnavailableError

log = logging.getLogger("crawler_sidecar.browser")

_playwright: Any = None
_browser: Any = None
_semaphore: Optional[asyncio.Semaphore] = None
_connect_lock: Optional[asyncio.Lock] = None

# CDP 不可达负缓存：Chrome 未启动时避免每次请求重复触发 4s Playwright 握手超时
_DEFAULT_CDP_NEG_CACHE_SEC = 15.0
_cdp_fail_until: float = 0.0
_cdp_last_error: str = ""


def reset_cdp_neg_cache() -> None:
    """清空 CDP 不可达负缓存，供显式 refresh=1 或单元测试调用。"""
    global _cdp_fail_until, _cdp_last_error
    _cdp_fail_until = 0.0
    _cdp_last_error = ""


def _neg_cache_seconds() -> float:
    try:
        return max(0.0, float(os.getenv("CRAWLER_CDP_NEG_CACHE_SEC", str(_DEFAULT_CDP_NEG_CACHE_SEC))))
    except ValueError:
        return _DEFAULT_CDP_NEG_CACHE_SEC


def _probe_cdp_http(cdp_url: str, timeout: float = 0.4) -> tuple[bool, str]:
    """通过纯 HTTP 短超时预检 Chrome CDP /json/version，绕过系统代理以免误伤本机回环。"""
    target = f"{cdp_url.rstrip("/")}/json/version"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(target, method="GET")
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(resp.status)
            if status == 200:
                return True, ""
            return False, f"HTTP {status}"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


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
    """拿到一个活的 CDP 连接；断了就重连，不可达时 0.4s 预检快失败并进入负缓存冷却。"""
    global _playwright, _browser, _cdp_fail_until, _cdp_last_error
    if _browser is not None and _browser.is_connected():
        return _browser
    s = get_settings()
    if time.monotonic() < _cdp_fail_until:
        raise BrowserUnavailableError(
            f"CDP 处于不可达冷却期 {s.cdp_url}: {_cdp_last_error}"
        )
    async with _get_connect_lock():
        # 双检：等锁期间可能已被别的协程连上或刚进入冷却期
        if _browser is not None and _browser.is_connected():
            return _browser
        if time.monotonic() < _cdp_fail_until:
            raise BrowserUnavailableError(
                f"CDP 处于不可达冷却期 {s.cdp_url}: {_cdp_last_error}"
            )
        # 仅当 Chrome CDP HTTP 端确实响应 200 时才拉起 Playwright 枚举 target，
        # 否则立刻设置负缓存并快速失败，避免 2 次重试 + sleep(2.0) 卡死调用方 4 秒。
        ok, reason = await asyncio.to_thread(_probe_cdp_http, s.cdp_url, 0.4)
        if not ok:
            neg_sec = _neg_cache_seconds()
            _cdp_fail_until = time.monotonic() + neg_sec
            _cdp_last_error = reason
            log.warning("CDP 预检不可达，进入 %.1fs 冷却 %s: %s", neg_sec, s.cdp_url, reason[:120])
            raise BrowserUnavailableError(f"连不上 CDP {s.cdp_url}: {reason}")
        _cdp_fail_until = 0.0
        _cdp_last_error = ""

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
            _cdp_fail_until = time.monotonic() + _neg_cache_seconds()
            _cdp_last_error = str(last)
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


def has_active_browser() -> bool:
    """只读判断当前进程是否已持有活的 CDP 连接（纯内存，零阻塞）。"""
    return bool(_browser is not None and _browser.is_connected())


async def is_connected(*, timeout: float = 0.3) -> bool:
    """轻量探活：优先读已有连接状态，否则以短超时探测 CDP /json/version，绝不触发 4s 重试握手。

    常驻监控请用它，不要用 /healthz?deep=1 —— 深度检查会新开页面访问
    微博/知乎/贴吧，高频调用会在用户 Chrome 里反复弹标签。
    """
    if has_active_browser():
        return True
    cdp_url = get_settings().cdp_url.rstrip("/")
    try:
        ok, _ = await asyncio.to_thread(_probe_cdp_http, cdp_url, timeout)
        return ok
    except Exception:  # noqa: BLE001
        return False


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
