from app.models import Comment, CrawlResult, Item, Profile


def test_crawl_result_defaults_are_empty_not_none():
    r = CrawlResult(platform="weibo")
    assert r.items == [] and r.comments == [] and r.errors == []
    assert r.profile is None


def test_comment_top_level_has_null_parent():
    c = Comment(item_key="k", comment_id="c1")
    assert c.parent_id is None


def test_profile_missing_counts_stay_none_not_zero():
    """贴吧无粉丝数、知乎无关注数 —— 必须留 None，不能填 0 假装有值。"""
    p = Profile(platform="tieba", account_id="tb.1.x")
    assert p.follower_count is None
    assert p.following_count is None


def test_item_serializes_to_expected_keys():
    item = Item(item_key="a1", url="https://x/1", title="T", content="C")
    d = item.model_dump()
    assert set(d) == {"item_key", "url", "title", "content", "author",
                      "published_at", "stats"}
