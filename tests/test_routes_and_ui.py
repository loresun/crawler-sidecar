"""HTTP 路由异步化、/healthz ?deep=1&refresh=1 缓存与前端兜底单测。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient

from app import routes, store
from app.config import get_settings
from app.main import app


@pytest.fixture()
def standalone_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    s = get_settings()
    monkeypatch.setattr(s, "standalone", True, raising=False)
    monkeypatch.setattr(s, "db_backend", "sqlite", raising=False)
    monkeypatch.setattr(s, "sqlite_path", str(tmp_path / "crawler_routes.db"), raising=False)
    store.reset_cache()
    yield
    store.reset_cache()


def test_healthz_light_and_deep_refresh_cache(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(routes, "_HEALTH_CACHE", {"ts": 0.0, "data": None})
    monkeypatch.setattr(routes, "_LIGHT_HEALTH_CACHE", {"ts": 0.0, "browser_connected": False})

    light_calls = {"count": 0}

    async def fake_connected():
        light_calls["count"] += 1
        return True

    calls = {"count": 0}

    @asynccontextmanager
    async def fake_get_page():
        yield object()

    class FakeImpl:
        async def check_login(self, _page):
            calls["count"] += 1
            return True

    monkeypatch.setattr(routes, "is_connected", fake_connected)
    monkeypatch.setattr(routes, "get_page", fake_get_page)
    monkeypatch.setattr(routes, "REGISTRY", {"weibo": FakeImpl(), "zhihu": FakeImpl(), "tieba": FakeImpl()})

    c = TestClient(app)
    r_light = c.get("/healthz")
    assert r_light.status_code == 200
    body = r_light.json()
    assert body["ok"] is True
    assert body["browser_connected"] is True
    assert body["mode"] == "light"
    assert body["platforms"] == {}
    assert body["service"] == "crawler-sidecar"
    assert body["status"] == "ok"
    assert calls["count"] == 0
    assert light_calls["count"] == 1

    # Second light call within 15s TTL uses _LIGHT_HEALTH_CACHE
    r_alias = c.get("/health")
    assert r_alias.status_code == 200
    assert r_alias.json()["service"] == "crawler-sidecar"
    assert light_calls["count"] == 1

    # First deep=1 triggers checks
    r_deep1 = c.get("/healthz?deep=1")
    assert r_deep1.status_code == 200
    assert r_deep1.json()["mode"] == "deep"
    assert set(r_deep1.json()["platforms"]) == {"weibo", "zhihu", "tieba"}
    assert calls["count"] == 3

    # Second deep=1 uses cache
    r_deep2 = c.get("/healthz?deep=1")
    assert r_deep2.status_code == 200
    assert r_deep2.json().get("cached") is True
    assert calls["count"] == 3

    # refresh=1 bypasses cache
    r_refresh = c.get("/healthz?deep=1&refresh=1")
    assert r_refresh.status_code == 200
    assert r_refresh.json().get("cached") is not True
    assert calls["count"] == 6


def test_healthz_light_never_blocks_and_returns_r6_ok_when_browser_down(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(routes, "_LIGHT_HEALTH_CACHE", {"ts": 0.0, "browser_connected": False})

    async def slow_connected():
        await asyncio.sleep(2.0)
        return True

    monkeypatch.setattr(routes, "is_connected", slow_connected)
    c = TestClient(app)
    r = c.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["status"] == "ok"
    assert body["browser_connected"] is False


def test_standalone_routes_use_to_thread_and_return_data(standalone_env):
    store.save_result(
        {
            "platform": "zhihu",
            "items": [{"item_key": "1", "url": "https://zhihu.com/p/1", "title": "t", "content": "c"}],
            "comments": [],
        },
        keyword="test",
    )

    to_thread_calls = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    c = TestClient(app)
    with mock.patch("app.routes.asyncio.to_thread", side_effect=spy_to_thread):
        r_stats = c.get("/api/stats")
        assert r_stats.status_code == 200
        assert r_stats.json()["documents"] == 1

        r_docs = c.get("/api/documents")
        assert r_docs.status_code == 200
        assert r_docs.json()["total"] == 1

        r_sched = c.post(
            "/api/schedules",
            json={
                "name": "Rule 1",
                "cron": "0 9 * * *",
                "mode": "search",
                "platforms": ["zhihu"],
                "targets": ["AI"],
            },
        )
        assert r_sched.status_code == 200
        sid = r_sched.json()["id"]

        r_list = c.get("/api/schedules")
        assert r_list.status_code == 200
        assert len(r_list.json()["schedules"]) == 1

        r_del = c.delete(f"/api/schedules/{sid}")
        assert r_del.status_code == 200

    assert "stats" in to_thread_calls
    assert "list_documents" in to_thread_calls
    assert "create_schedule" in to_thread_calls
    assert "delete_schedule" in to_thread_calls


def test_index_html_platform_fallback_and_deep_refresh():
    c = TestClient(app)
    r = c.get("/")
    assert r.status_code == 200
    html = r.text
    assert "DEFAULT_PLATFORMS = ['weibo', 'zhihu', 'tieba']" in html
    assert "/healthz?deep=1" in html
    assert "refresh=1" in html
