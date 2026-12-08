from app.platforms.zhihu import html_to_text, profile_from_member, search_hit_to_item


def test_html_to_text_strips_tags_and_keeps_paragraph_breaks():
    assert html_to_text("<p>第一段</p><p>第二段</p>") == "第一段\n\n第二段"


def test_html_to_text_unescapes_entities():
    assert html_to_text("<p>a &amp; b &lt;c&gt;</p>") == "a & b <c>"


def test_html_to_text_handles_empty():
    assert html_to_text("") == ""
    assert html_to_text(None) == ""


def test_search_hit_to_item_maps_answer():
    item = search_hit_to_item({
        "object": {
            "type": "answer", "id": "777",
            "content": "<p>回答正文</p>",
            "created_time": 1753670000,
            "voteup_count": 12, "comment_count": 3,
            "author": {"name": "答主", "url_token": "tok"},
            "question": {"id": "555", "name": "问题标题"},
        },
    })
    assert item.item_key == "answer_777"
    assert item.url == "https://www.zhihu.com/question/555/answer/777"
    assert item.title == "问题标题"
    assert item.content == "回答正文"
    assert item.stats == {"voteup": 12, "comment": 3}
    assert item.author.name == "答主"
    assert item.published_at is not None


def test_search_hit_to_item_maps_article():
    item = search_hit_to_item({
        "object": {"type": "article", "id": "888", "title": "文章标题",
                   "content": "<p>文章正文</p>", "created": 1753670000,
                   "author": {"name": "作者", "url_token": "t2"}},
    })
    assert item.item_key == "article_888"
    assert item.url == "https://zhuanlan.zhihu.com/p/888"
    assert item.title == "文章标题"
    assert item.content == "文章正文"


def test_search_hit_to_item_strips_highlight_tags_from_title():
    """知乎搜索会把命中词包成 <em>，标题也得去标签，不能带进库。"""
    item = search_hit_to_item({
        "object": {"type": "answer", "id": "1", "excerpt": "正文",
                   "question": {"id": "2", "name": "你用<em>AI编程</em>用到什么深度了？"}},
    })
    assert item.title == "你用AI编程用到什么深度了？"

    art = search_hit_to_item({
        "object": {"type": "article", "id": "3",
                   "title": "最新<em>AI编程</em>工具横评", "content": "x"},
    })
    assert art.title == "最新AI编程工具横评"


def test_search_hit_to_item_answer_without_question_uses_short_url():
    """搜索返回的 answer 常不带 question 字段，不能拼出 /question//answer/ 畸形链接。"""
    item = search_hit_to_item({
        "object": {"type": "answer", "id": "2040154608979416694",
                   "excerpt": "正文"},
    })
    assert item.url == "https://www.zhihu.com/answer/2040154608979416694"


def test_search_hit_to_item_skips_unsupported_types():
    """搜索结果里混着用户卡片、广告等，非内容类直接丢掉。"""
    assert search_hit_to_item({"object": {"type": "people", "id": "1"}}) is None
    assert search_hit_to_item({}) is None


def test_html_to_text_handles_list_excerpt():
    """搜索结果的 excerpt 偶尔是 list（多段高亮片段）—— 不能抛 TypeError。"""
    assert html_to_text(["<p>第一段</p>", "<p>第二段</p>"]) == "第一段\n\n第二段"
    assert html_to_text([]) == ""


def test_search_hit_to_item_falls_back_to_excerpt():
    """搜索结果常只给 excerpt 不给 content —— 不能落一条空正文。"""
    item = search_hit_to_item({
        "object": {"type": "answer", "id": "9", "excerpt": "<p>摘要</p>",
                   "question": {"id": "1", "name": "q"}},
    })
    assert item.content == "摘要"


def test_search_hit_to_item_accepts_list_excerpt():
    """excerpt 为 list 时也要能落正文，不能整组 500。"""
    item = search_hit_to_item({
        "object": {"type": "answer", "id": "10",
                   "excerpt": ["<p>片段一</p>", "<p>片段二</p>"],
                   "question": {"id": "1", "name": "q"}},
    })
    assert item is not None
    assert item.content == "片段一\n\n片段二"


def test_profile_from_member_has_no_following_count():
    """知乎该接口不给关注数 —— 必须留 None，不能填 0。"""
    p = profile_from_member({"url_token": "tok", "name": "过水白",
                             "headline": "一句话", "follower_count": 331,
                             "answer_count": 79, "articles_count": 0,
                             "voteup_count": 397})
    assert p.platform == "zhihu" and p.account_id == "tok"
    assert p.follower_count == 331 and p.post_count == 79
    assert p.following_count is None
    assert p.verified is None
    assert p.extra == {"voteup_count": 397, "articles_count": 0}
    assert p.profile_url == "https://www.zhihu.com/people/tok"


def test_card_href_answer_full_form():
    """搜索页卡片 href：完整的 /question/x/answer/y。"""
    from app.platforms.zhihu import card_href_to_item_key
    assert card_href_to_item_key("/question/642650878/answer/2035642655955269537") == (
        "answer_2035642655955269537",
        "https://www.zhihu.com/question/642650878/answer/2035642655955269537")


def test_card_href_article_protocol_relative():
    """文章链接是协议相对的 //zhuanlan.zhihu.com/p/xxx，别当成路径。"""
    from app.platforms.zhihu import card_href_to_item_key
    assert card_href_to_item_key("//zhuanlan.zhihu.com/p/675509396") == (
        "article_675509396", "https://zhuanlan.zhihu.com/p/675509396")


def test_card_href_bare_answer():
    from app.platforms.zhihu import card_href_to_item_key
    assert card_href_to_item_key("/answer/123") == (
        "answer_123", "https://www.zhihu.com/answer/123")


def test_card_href_unrecognized_returns_none():
    from app.platforms.zhihu import card_href_to_item_key
    assert card_href_to_item_key("") is None
    assert card_href_to_item_key("/people/someone") is None
    assert card_href_to_item_key("https://example.com/x") is None
