from app.platforms.tieba import (extract_portrait_id, profile_from_panel,
                                 thread_to_item)

_REAL_PORTRAIT_URL = ("https://gss0.bdstatic.com/6LZ1dD3d1sgCo2Kml5_Y_D3/sys/"
                      "portrait/item/tb.1.5e4db8d5.5gaYwcs1v9li7T2ZKYmtDg?t=1745975537")


def test_extract_portrait_id_pulls_id_out_of_full_url():
    """user.portrait 是完整头像 URL，creator 要的只是 tb.1.xxx.yyy 那段。"""
    assert extract_portrait_id(_REAL_PORTRAIT_URL) == \
        "tb.1.5e4db8d5.5gaYwcs1v9li7T2ZKYmtDg"


def test_extract_portrait_id_passthrough_and_none():
    assert extract_portrait_id("tb.1.abc.def") == "tb.1.abc.def"
    assert extract_portrait_id(None) is None
    assert extract_portrait_id("") is None
    assert extract_portrait_id("garbage") is None


def test_thread_to_item_maps_real_search_shape():
    """字段名按实测的 multsearch card.data 走：作者容器是 user，主键是 user_id。"""
    item = thread_to_item({
        "tid": "10815174121",
        "title": "请教一下ai编程问题",
        "content": "国企派遣马上就要被裁了",
        "user": {"show_nickname": "雨梦不眠", "user_id": 722436819,
                 "portrait": _REAL_PORTRAIT_URL},
        "create_time": 1750665540,
        "post_num": 106,
        "like_num": 3,
    })
    assert item.item_key == "10815174121"
    assert item.url == "https://tieba.baidu.com/p/10815174121"
    assert item.title == "请教一下ai编程问题"
    assert item.content == "国企派遣马上就要被裁了"
    assert item.author.name == "雨梦不眠"
    # 用 portrait 段做 account_id，才能直接喂给 creator 模式
    assert item.author.id == "tb.1.5e4db8d5.5gaYwcs1v9li7T2ZKYmtDg"
    assert item.stats == {"reply": 106, "like": 3}
    assert item.published_at is not None


def test_thread_to_item_falls_back_to_user_id_without_portrait():
    item = thread_to_item({"tid": "1", "title": "t",
                           "user": {"user_name": "某人", "user_id": 999}})
    assert item.author.name == "某人"
    assert item.author.id == "999"


def test_thread_to_item_falls_back_to_title_when_no_content():
    """搜索列表项可能只有标题 —— 用标题兜底，不要留空正文。"""
    item = thread_to_item({"tid": "1", "title": "只有标题"})
    assert item.content == "只有标题"


def test_thread_to_item_strips_html_from_content():
    item = thread_to_item({"tid": "1", "title": "t",
                           "content": "<em>高亮</em>正文"})
    assert item.content == "高亮正文"


def test_thread_to_item_tolerates_missing_user():
    item = thread_to_item({"tid": "2", "title": "t"})
    assert item.author.name is None
    assert item.author.id is None


def test_thread_to_item_omits_stats_when_absent():
    """没有回复数就别造一个 0 出来。"""
    item = thread_to_item({"tid": "3", "title": "t"})
    assert item.stats == {}


def test_profile_from_panel_has_no_follower_count():
    """贴吧面板不给粉丝数 —— 留 None；吧龄进 extra。"""
    p = profile_from_panel({"name": "一个知识匠", "post_num": 7, "tb_age": "12.3",
                            "portrait": "tb.1.abc.def"}, "tb.1.abc.def")
    assert p.platform == "tieba" and p.account_id == "tb.1.abc.def"
    assert p.nickname == "一个知识匠" and p.post_count == 7
    assert p.follower_count is None and p.following_count is None
    assert p.extra == {"tb_age": "12.3"}
    assert p.avatar_url and "tb.1.abc.def" in p.avatar_url
