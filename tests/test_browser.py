import pytest

from app.browser import _pick_context
from app.errors import BrowserUnavailableError


class _FakeBrowser:
    def __init__(self, contexts):
        self.contexts = contexts


def test_pick_context_returns_first_existing_context():
    """必须复用默认 context —— 它才带用户登录态。"""
    sentinel = object()
    assert _pick_context(_FakeBrowser([sentinel, object()])) is sentinel


def test_pick_context_raises_when_no_context():
    with pytest.raises(BrowserUnavailableError):
        _pick_context(_FakeBrowser([]))


import asyncio
import time
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient

from app import browser, routes
from app.main import app


def test_ensure_browser_fast_fails_and_uses_negative_cache(monkeypatch: pytest.MonkeyPatch):
    """CDP HTTP 预检失败时应 0.4s 内快速失败并命中负缓存，跳过 4s Playwright 重试。"""
    browser.reset_cdp_neg_cache()
    monkeypatch.setattr(browser, "_browser", None)
    monkeypatch.setenv("CRAWLER_CDP_NEG_CACHE_SEC", "15")

    probe_calls = {"count": 0}

    def fake_probe(_url: str, timeout: float = 0.4):
        probe_calls["count"] += 1
        return False, "Connection refused"

    monkeypatch.setattr(browser, "_probe_cdp_http", fake_probe)
    pw_mock = mock.MagicMock()
    monkeypatch.setattr(browser, "async_playwright", pw_mock)

    t0 = time.monotonic()
    with pytest.raises(BrowserUnavailableError):
        asyncio.run(browser._ensure_browser())
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5
    assert probe_calls["count"] == 1
    assert pw_mock.call_count == 0

    # 冷却期内第二次调用直接命中负缓存，不重复预检
    with pytest.raises(BrowserUnavailableError):
        asyncio.run(browser._ensure_browser())
    assert probe_calls["count"] == 1

    # 清空负缓存且预检成功时，应正常走 Playwright connect_over_cdp
    browser.reset_cdp_neg_cache()
    monkeypatch.setattr(browser, "_probe_cdp_http", lambda _u, timeout=0.4: (True, ""))
    fake_browser = SimpleNamespace(is_connected=lambda: True)

    class _FakePW:
        async def start(self):
            return SimpleNamespace(
                chromium=SimpleNamespace(connect_over_cdp=mock.AsyncMock(return_value=fake_browser))
            )

    monkeypatch.setattr(browser, "async_playwright", lambda: _FakePW())
    got = asyncio.run(browser._ensure_browser())
    assert got is fake_browser
    monkeypatch.setattr(browser, "_browser", None)
    browser.reset_cdp_neg_cache()


def test_healthz_deep_fast_fails_when_cdp_unreachable(monkeypatch: pytest.MonkeyPatch):
    """Chrome 未开启时 /healthz?deep=1 必须在 < 0.5s 内返回且保留原有契约字段。"""
    browser.reset_cdp_neg_cache()
    monkeypatch.setattr(browser, "_browser", None)
    monkeypatch.setattr(routes, "_HEALTH_CACHE", {"ts": 0.0, "data": None})
    monkeypatch.setattr(browser, "_probe_cdp_http", lambda _u, timeout=0.4: (False, "Connection refused"))

    c = TestClient(app)
    t0 = time.monotonic()
    r = c.get("/healthz?deep=1")
    elapsed = time.monotonic() - t0
    assert r.status_code == 200
    assert elapsed < 0.5
    body = r.json()
    assert body["mode"] == "deep"
    assert body["browser_connected"] is False
    assert "error" in body

    # 15s 短TTL 缓存命中，不重复触发报错
    r2 = c.get("/healthz?deep=1")
    assert r2.status_code == 200
    assert r2.json().get("cached") is True
    browser.reset_cdp_neg_cache()
