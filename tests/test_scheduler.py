"""独立模式的定时采集：cron 校验、CRUD、规则落库。

跑规则本身要连浏览器，不在单测覆盖范围；这里守住的是
「非法规则进不了库」和「增删改立即反映到列表」。
"""
import pytest

from app import scheduler, store
from app.config import get_settings


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", str(tmp_path / "sched.db"), raising=False)
    monkeypatch.setattr(s, "db_backend", "sqlite", raising=False)
    monkeypatch.setattr(s, "standalone", True, raising=False)
    store.reset_cache()
    yield
    store.reset_cache()


def _rule(**over):
    d = {"name": "AI 编程日更", "cron": "0 9 * * *", "mode": "search",
         "platforms": ["zhihu", "weibo"], "targets": ["AI 编程", "Claude Code"],
         "enabled": True, "limit": 20, "with_comments": True, "comment_limit": 20}
    d.update(over)
    return d


def test_parse_cron_accepts_five_fields():
    assert scheduler.parse_cron("30 9 * * 1-5") is not None


def test_parse_cron_rejects_wrong_field_count():
    with pytest.raises(ValueError, match="5 段"):
        scheduler.parse_cron("0 9 * *")


def test_parse_cron_rejects_garbage():
    with pytest.raises(ValueError, match="非法"):
        scheduler.parse_cron("a b c d e")


def test_create_then_list():
    r = scheduler.create_schedule(_rule())
    assert r["id"] > 0
    assert r["platforms"] == ["zhihu", "weibo"]
    assert r["targets"] == ["AI 编程", "Claude Code"]
    assert r["enabled"] is True and r["with_comments"] is True
    assert r["limit"] == 20
    assert [x["name"] for x in scheduler.list_schedules()] == ["AI 编程日更"]


def test_create_rejects_bad_cron():
    with pytest.raises(ValueError):
        scheduler.create_schedule(_rule(cron="每天九点"))
    assert scheduler.list_schedules() == []


def test_create_rejects_empty_name_platforms_targets():
    for bad in (_rule(name="  "), _rule(platforms=[]), _rule(targets=["", "  "])):
        with pytest.raises(ValueError):
            scheduler.create_schedule(bad)
    assert scheduler.list_schedules() == []


def test_create_rejects_unknown_mode():
    with pytest.raises(ValueError, match="mode"):
        scheduler.create_schedule(_rule(mode="whatever"))


def test_targets_are_trimmed_and_blanks_dropped():
    r = scheduler.create_schedule(_rule(targets=[" AI 编程 ", "", "  ", "Codex"]))
    assert r["targets"] == ["AI 编程", "Codex"]


def test_update_changes_fields():
    r = scheduler.create_schedule(_rule())
    up = scheduler.update_schedule(r["id"], _rule(name="改过了", cron="0 8 * * *",
                                                  enabled=False))
    assert up["name"] == "改过了" and up["cron"] == "0 8 * * *"
    assert up["enabled"] is False


def test_update_missing_returns_none():
    assert scheduler.update_schedule(9999, _rule()) is None


def test_update_rejects_invalid_and_keeps_old():
    r = scheduler.create_schedule(_rule())
    with pytest.raises(ValueError):
        scheduler.update_schedule(r["id"], _rule(cron="坏的"))
    assert scheduler.get_schedule(r["id"])["cron"] == "0 9 * * *"


def test_delete():
    r = scheduler.create_schedule(_rule())
    assert scheduler.delete_schedule(r["id"]) is True
    assert scheduler.list_schedules() == []
    assert scheduler.delete_schedule(r["id"]) is False


def test_creator_mode_rule_roundtrips():
    r = scheduler.create_schedule(_rule(mode="creator", targets=["1648598667"],
                                        platforms=["weibo"]))
    assert r["mode"] == "creator" and r["targets"] == ["1648598667"]


def test_start_is_noop_in_sidecar_mode(monkeypatch):
    """边车模式不该起调度器 —— 那边数据在 8305，调度也归它。"""
    monkeypatch.setattr(get_settings(), "standalone", False, raising=False)
    assert scheduler.start() == 0
