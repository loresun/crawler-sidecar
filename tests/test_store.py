"""独立 SQLite 存储：落库、去重、评论树、资料卡。"""
import pytest

from app import store
from app.config import get_settings


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    """每个用例一个独立库文件，互不干扰。"""
    s = get_settings()
    monkeypatch.setattr(s, "sqlite_path", str(tmp_path / "t.db"), raising=False)
    monkeypatch.setattr(s, "db_backend", "sqlite", raising=False)
    store.reset_cache()
    yield
    store.reset_cache()


def _result(platform="zhihu", url="https://z/1", with_profile=False):
    r = {
        "platform": platform,
        "items": [{"item_key": "k1", "url": url, "title": "标题", "content": "正文",
                   "author": {"name": "作者", "id": "u1"},
                   "published_at": "2026-07-20T10:00:00", "stats": {"voteup": 5}}],
        "comments": [
            {"item_key": "k1", "comment_id": "c1", "parent_id": None,
             "author_name": "甲", "content": "顶级", "like_count": 9},
            {"item_key": "k1", "comment_id": "c2", "parent_id": "c1",
             "author_name": "乙", "content": "子回复", "like_count": 1},
        ],
        "errors": [],
    }
    if with_profile:
        r["profile"] = {"platform": platform, "account_id": "u1", "nickname": "作者",
                        "follower_count": 100, "extra": {"voteup_count": 7}}
    return r


def test_save_creates_then_updates_on_same_url():
    first = store.save_result(_result(), keyword="AI")
    assert first["saved"] == 1 and first["updated"] == 0
    second = store.save_result(_result(), keyword="AI")
    assert second["saved"] == 0 and second["updated"] == 1
    assert store.stats()["documents"] == 1


def test_save_records_comments_and_links_doc_id():
    store.save_result(_result())
    docs = store.list_documents()
    doc_id = docs["items"][0]["id"]
    assert docs["items"][0]["comment_count"] == 2
    detail = store.get_document(doc_id)
    assert len(detail["comments"]) == 1                 # 一个顶级
    assert detail["comments"][0]["comment_id"] == "c1"
    assert [c["comment_id"] for c in detail["comments"][0]["children"]] == ["c2"]


def test_comments_are_idempotent():
    store.save_result(_result())
    store.save_result(_result())
    assert store.stats()["comments"] == 2


def test_items_without_url_are_skipped():
    r = _result()
    r["items"][0]["url"] = ""
    out = store.save_result(r)
    assert out["skipped"] == 1 and out["saved"] == 0


def test_profile_saved_only_when_present():
    store.save_result(_result())
    assert store.stats()["accounts"] == 0
    out = store.save_result(_result(with_profile=True))
    assert out["account_saved"] is True
    accs = store.list_accounts()
    assert accs[0]["nickname"] == "作者"
    assert accs[0]["extra"] == {"voteup_count": 7}
    assert accs[0]["last_synced_at"] is not None


def test_stats_and_list_filter_by_platform():
    store.save_result(_result("zhihu", "https://z/1"))
    store.save_result(_result("weibo", "https://w/1"))
    assert store.stats()["documents"] == 2
    only = store.list_documents(platform="weibo")
    assert only["total"] == 1 and only["items"][0]["platform"] == "weibo"


def test_list_documents_keyword_filter():
    store.save_result(_result("zhihu", "https://z/1"))
    r = _result("zhihu", "https://z/2")
    r["items"][0]["title"] = "另一个标题"
    r["items"][0]["content"] = "不同内容"
    r["comments"] = []
    store.save_result(r)
    hit = store.list_documents(keyword="另一个")
    assert hit["total"] == 1


def test_stats_parses_json_columns():
    store.save_result(_result())
    doc = store.list_documents()["items"][0]
    assert doc["stats"] == {"voteup": 5}


def test_get_document_missing_returns_none():
    assert store.get_document(12345) is None
