from app.platforms.weibo import (mblog_to_item, normalize_weibo_url,
                                 parse_weibo_time, profile_from_user)


def test_profile_from_user_maps_all_counts():
    p = profile_from_user({"id": 1648598667, "screen_name": "星腾",
                           "description": "简介", "followers_count": 420,
                           "friends_count": 2527, "statuses_count": 2211,
                           "verified": False, "avatar_hd": "https://img/x.jpg"})
    assert p.platform == "weibo" and p.account_id == "1648598667"
    assert p.nickname == "星腾" and p.follower_count == 420
    assert p.following_count == 2527 and p.post_count == 2211
    assert p.verified is False
    assert p.profile_url == "https://weibo.com/u/1648598667"


def test_profile_from_user_tolerates_empty():
    p = profile_from_user({})
    assert p.account_id == "" and p.profile_url is None
    assert p.follower_count is None


def test_normalize_weibo_url_strips_refer_flag():
    """搜索页链接带 ?refer_flag=，该值会变；source_url 是去重键，不剥会重复入库。"""
    assert normalize_weibo_url(
        "https://weibo.com/2208787052/RaMrb855v?refer_flag=1001030103_"
    ) == "https://weibo.com/2208787052/RaMrb855v"


def test_normalize_weibo_url_strips_fragment_and_tolerates_empty():
    assert normalize_weibo_url("https://weibo.com/1/a#c") == "https://weibo.com/1/a"
    assert normalize_weibo_url("") == ""


def test_parse_weibo_time_converts_to_iso():
    assert parse_weibo_time("Mon Jul 28 22:46:49 +0800 2025") == "2025-07-28T22:46:49+08:00"


def test_parse_weibo_time_returns_none_on_garbage():
    assert parse_weibo_time("") is None
    assert parse_weibo_time("not a date") is None


def test_mblog_to_item_prefers_text_raw_over_html_text():
    """text 带 HTML 标签，text_raw 是干净正文 —— 必须优先取 text_raw。"""
    item = mblog_to_item({
        "id": 5000, "idstr": "5000", "mblogid": "PabcD",
        "text_raw": "干净正文", "text": "<a href=x>带标签</a>",
        "created_at": "Mon Jul 28 22:46:49 +0800 2025",
        "user": {"id": 42, "screen_name": "某人"},
        "reposts_count": 1, "comments_count": 2, "attitudes_count": 3,
    })
    assert item.content == "干净正文"
    assert item.item_key == "5000"
    assert item.url == "https://weibo.com/42/PabcD"
    assert item.author.name == "某人"
    assert item.stats == {"reposts": 1, "comments": 2, "attitudes": 3}
    assert item.published_at == "2025-07-28T22:46:49+08:00"


def test_mblog_to_item_title_is_truncated_content():
    """微博没有标题字段，用正文前 60 字顶上，便于文档列表展示。"""
    item = mblog_to_item({"idstr": "1", "mblogid": "m", "text_raw": "长" * 100,
                          "user": {"id": 1}})
    assert len(item.title) == 60
