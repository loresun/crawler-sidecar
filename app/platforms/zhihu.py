"""知乎。所有请求都在 zhihu.com 页面上下文内 fetch —— 页面 JS 环境自带
x-zse-96 / x-zst-81 签名，裸 httpx 拿不到。
"""
from __future__ import annotations

import asyncio
import html as html_mod
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from playwright.async_api import Page

from app.browser import goto, polite_sleep
from app.errors import CrawlerError, LoginExpiredError, RateLimitError
from app.models import Author, Comment, CrawlResult, Item, ItemError, Profile
from app.platforms.base import BasePlatform

log = logging.getLogger("crawler_sidecar.zhihu")

_BLOCK_TAGS = re.compile(r"</(p|div|br|li|h[1-6])\s*>", re.I)
_TAGS = re.compile(r"<[^>]+>")

_PAGE_SIZE = 20     # search_v3 每页固定取 20，滤掉非内容卡片后再看够不够

_ANSWER_INCLUDE = ("content,voteup_count,comment_count,created_time,"
                   "author.name,author.url_token")
_MEMBER_INCLUDE = ("follower_count,answer_count,articles_count,"
                   "voteup_count,headline")


def html_to_text(html: Any) -> str:
    """知乎正文是 HTML，转成带段落分隔的纯文本（markdown 里也读得通）。

    搜索结果的 excerpt 偶尔是 list（多段高亮片段）而不是 str，直接进正则
    会抛 TypeError: expected string or bytes-like object, got 'list'，
    整组采集随之 500。这里先归一成字符串再处理。
    """
    if not html:
        return ""
    if isinstance(html, (list, tuple)):
        html = "".join(str(part) for part in html)
    elif not isinstance(html, str):
        html = str(html)
    text = _BLOCK_TAGS.sub("\n", html)
    text = _TAGS.sub("", text)
    text = html_mod.unescape(text)
    lines = [ln.strip() for ln in text.split("\n")]
    return "\n\n".join(ln for ln in lines if ln)


def _ts_to_iso(ts: Any) -> Optional[str]:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def search_hit_to_item(hit: Dict[str, Any]) -> Optional[Item]:
    """搜索结果一项 -> Item。非 answer/article 类型返回 None（用户卡片、广告等）。"""
    obj = (hit or {}).get("object") or {}
    otype = obj.get("type")
    oid = str(obj.get("id") or "")
    if not oid:
        return None
    author = obj.get("author") or {}
    # 搜索结果常只给 excerpt 不给 content，不能落一条空正文
    content = html_to_text(obj.get("content") or obj.get("excerpt") or "")
    stats = {"voteup": obj.get("voteup_count") or 0,
             "comment": obj.get("comment_count") or 0}

    if otype == "answer":
        # 搜索返回的 answer 对象常常不带 question 字段，拼出来会是
        # /question//answer/xxx 这种畸形链接；此时退到 /answer/{id}（知乎会跳转）
        qid = str((obj.get("question") or {}).get("id") or "")
        url = (f"https://www.zhihu.com/question/{qid}/answer/{oid}" if qid
               else f"https://www.zhihu.com/answer/{oid}")
        return Item(
            item_key=f"answer_{oid}",
            url=url,
            # 标题也要去标签：搜索结果会把命中词包成 <em>，直接存会带进库
            title=html_to_text((obj.get("question") or {}).get("name") or ""),
            content=content,
            author=Author(name=author.get("name"), id=author.get("url_token")),
            published_at=_ts_to_iso(obj.get("created_time")),
            stats=stats,
        )
    if otype == "article":
        return Item(
            item_key=f"article_{oid}",
            url=f"https://zhuanlan.zhihu.com/p/{oid}",
            title=html_to_text(obj.get("title") or ""),
            content=content,
            author=Author(name=author.get("name"), id=author.get("url_token")),
            published_at=_ts_to_iso(obj.get("created") or obj.get("created_time")),
            stats=stats,
        )
    return None


def profile_from_member(m: Dict[str, Any]) -> Profile:
    token = m.get("url_token") or ""
    extra: Dict[str, Any] = {}
    if m.get("voteup_count") is not None:
        extra["voteup_count"] = m.get("voteup_count")
    if m.get("articles_count") is not None:
        extra["articles_count"] = m.get("articles_count")
    return Profile(
        platform="zhihu",
        account_id=token,
        nickname=m.get("name"),
        avatar_url=m.get("avatar_url"),
        description=m.get("headline"),
        follower_count=m.get("follower_count"),
        following_count=None,        # 知乎该口不返回关注数，留 None 而非 0
        post_count=m.get("answer_count"),
        verified=None,
        profile_url=f"https://www.zhihu.com/people/{token}" if token else None,
        extra=extra,
    )


_FETCH_JSON = """async ([url]) => {
    const r = await fetch(url, {credentials: 'include'});
    let body = null;
    try { body = await r.json(); } catch (e) { body = null; }
    return {status: r.status, body};
}"""


async def _fetch(page: Page, url: str) -> Dict[str, Any]:
    """取 JSON。

    ⚠️ 知乎的 401 **不能直接当登录过期**：实测冷启动后第一发常返 401，
    紧接着重试就 200。直接判定会触发 8305 侧的飞书告警，害人白跑一趟去重登。
    所以 401/403 时先重试一次，仍失败再用 /api/v4/me 确认账号是否真的掉了，
    只有 me 也不认才抛 LoginExpiredError。
    """
    res = await page.evaluate(_FETCH_JSON, [url])
    status = res.get("status")
    if status == 429:
        raise RateLimitError("知乎返回 429，触发限流")
    if status not in (401, 403):
        return res

    await asyncio.sleep(1.5)
    res = await page.evaluate(_FETCH_JSON, [url])
    status = res.get("status")
    if status not in (401, 403):
        log.info("知乎 %s 首发 401/403，重试后恢复", url[:60])
        return res

    me = await page.evaluate(_FETCH_JSON, ["/api/v4/me"])
    if (me.get("body") or {}).get("id"):
        # 账号还在，是这个接口自己的问题，别误报登录过期
        raise CrawlerError(f"知乎 {url[:60]} 持续返回 {status}（账号仍有效）")
    raise LoginExpiredError(f"知乎返回 {status}，且 /api/v4/me 也不认，登录态已失效")


def card_href_to_item_key(href: str) -> Optional[tuple]:
    """搜索页卡片的 href -> (item_key, 绝对 URL)。认不出返回 None。

    实测两种形态：``//zhuanlan.zhihu.com/p/675509396``（文章，注意是协议相对）
    与 ``/question/642650878/answer/2035642655955269537``（回答）。
    """
    if not href:
        return None
    if href.startswith("//"):
        href = "https:" + href
    m = re.search(r"/question/(\d+)/answer/(\d+)", href)
    if m:
        return (f"answer_{m.group(2)}",
                f"https://www.zhihu.com/question/{m.group(1)}/answer/{m.group(2)}")
    m = re.search(r"zhuanlan\.zhihu\.com/p/(\d+)", href)
    if m:
        return f"article_{m.group(1)}", f"https://zhuanlan.zhihu.com/p/{m.group(1)}"
    m = re.search(r"/answer/(\d+)", href)
    if m:
        return f"answer_{m.group(1)}", f"https://www.zhihu.com/answer/{m.group(1)}"
    return None


_EXTRACT_CARDS = """(limit) => {
    const out = [];
    for (const c of document.querySelectorAll('.SearchResult-Card')) {
        if (out.length >= limit) break;
        const t = c.querySelector('h2, .ContentItem-title');
        const a = c.querySelector('h2 a, .ContentItem-title a, a[href*="/answer/"], a[href*="zhuanlan"]');
        if (!a) continue;
        const title = t ? t.innerText.trim() : '';
        // 摘要：整卡文本去掉标题。比猜 .RichText/.Highlight 这些类名抗改版。
        let body = (c.innerText || '').trim();
        if (title && body.startsWith(title)) body = body.slice(title.length).trim();
        body = body.replace(/\n?阅读全文.*$/s, '').trim();
        out.push({title, href: a.getAttribute('href'), body: body.slice(0, 4000)});
    }
    return out;
}"""


class Zhihu(BasePlatform):
    name = "zhihu"

    async def _ensure_origin(self, page: Page) -> None:
        if "zhihu.com" not in (page.url or ""):
            await goto(page, "https://www.zhihu.com/")

    async def check_login(self, page: Page) -> bool:
        await self._ensure_origin(page)
        try:
            res = await _fetch(page, "/api/v4/me")
        except LoginExpiredError:
            return False
        return bool((res.get("body") or {}).get("id"))

    async def search(self, page: Page, keyword: str, limit: int, page_no: int,
                     with_comments: bool, comment_limit: int) -> CrawlResult:
        """按 limit 收够**可入库**的条目。

        知乎每页混着 ai_zhida / knowledge_ad / relevant_query 这些非内容卡片
        （实测 20 条里只有 16 条是 answer/article），把 limit 直接透传给 API
        会严重欠收，所以固定按 20 条一页翻，滤完不够就继续翻。
        """
        await self._ensure_origin(page)
        result = CrawlResult(platform=self.name)
        offset = (page_no - 1) * _PAGE_SIZE
        seen_types: set = set()
        empty_pages = 0

        while len(result.items) < limit and empty_pages < 2:
            url = (f"/api/v4/search_v3?t=general&q={quote(keyword)}"
                   f"&correction=1&offset={offset}&limit={_PAGE_SIZE}")
            try:
                res = await _fetch(page, url)
            except CrawlerError as exc:
                # search_v3 被风控（403 但账号仍有效）。别让整次采集失败 ——
                # 搜索页面本身是知乎自己的 JS 带签名请求渲染出来的，
                # 退到读它的 DOM 还能拿到结果，只是没有正文全文。
                if result.items:
                    break                    # 已经收了一些，就用这些
                log.warning("知乎 API 被拦(%s)，退到搜索页 DOM", str(exc)[:80])
                return await self._search_via_page(page, keyword, limit,
                                                   with_comments, comment_limit)
            raw = (res.get("body") or {}).get("data") or []
            if not raw:
                break
            before = len(result.items)
            for hit in raw:
                if len(result.items) >= limit:
                    break
                if isinstance(hit, dict):
                    seen_types.add(str((hit.get("object") or {}).get("type")))
                item = search_hit_to_item(hit)
                if item:
                    result.items.append(item)
            empty_pages = 0 if len(result.items) > before else empty_pages + 1
            offset += _PAGE_SIZE
            if len(result.items) < limit:
                await polite_sleep()

        if not result.items:
            result.errors.append(ItemError(
                url=None,
                error=f"未解析到可入库内容，返回类型={sorted(seen_types) or '空'}"))
        if with_comments and comment_limit:
            await self._attach_comments(page, result, comment_limit)
        return result

    async def _search_via_page(self, page: Page, keyword: str, limit: int,
                               with_comments: bool, comment_limit: int) -> CrawlResult:
        """API 被风控时的退路：读搜索页渲染好的卡片。

        代价说清楚：卡片里只有摘要没有正文全文，也没有点赞/评论数 ——
        比整次采集失败强，但不如走 API。评论仍照常抓（那是另一个接口）。
        """
        result = CrawlResult(platform=self.name)
        await goto(page, f"https://www.zhihu.com/search?type=content&q={quote(keyword)}")
        await page.wait_for_timeout(3000)     # 卡片是前端渲染的，等一下
        cards = await page.evaluate(_EXTRACT_CARDS, limit)

        for c in cards:
            parsed = card_href_to_item_key(c.get("href") or "")
            if not parsed:
                continue
            item_key, url = parsed
            result.items.append(Item(
                item_key=item_key,
                url=url,
                title=c.get("title") or "",
                content=c.get("body") or c.get("title") or "",
                author=Author(),              # 卡片上作者位置不稳定，不硬猜
                published_at=None,
                stats={},
            ))

        if not result.items:
            result.errors.append(ItemError(
                url=None, error="API 被风控且搜索页也没解析到卡片"))
        else:
            result.errors.append(ItemError(
                url=None,
                error=f"知乎 API 被风控，已退到搜索页 DOM，取回 {len(result.items)} 条"
                      f"（只有摘要，无正文全文）"))

        if with_comments and comment_limit:
            await self._attach_comments(page, result, comment_limit)
        return result

    async def _attach_comments(self, page: Page, result: CrawlResult,
                               comment_limit: int) -> None:
        for item in result.items:
            kind, _, oid = item.item_key.partition("_")
            if kind not in ("answer", "article") or not oid:
                continue
            await polite_sleep()
            try:
                res = await _fetch(
                    page,
                    f"/api/v4/comment_v5/{kind}s/{oid}/root_comment"
                    f"?order_by=score&limit={comment_limit}")
                for c in ((res.get("body") or {}).get("data") or []):
                    result.comments.append(self._to_comment(item.item_key, c, None))
                    for sub in (c.get("child_comments") or []):
                        if not isinstance(sub, dict):
                            continue
                        result.comments.append(
                            self._to_comment(item.item_key, sub, str(c.get("id") or "")))
            except Exception as exc:  # noqa: BLE001
                result.errors.append(ItemError(url=item.url, error=f"评论抓取失败: {exc}"))

    @staticmethod
    def _to_comment(item_key: str, c: Dict[str, Any], parent_id: Optional[str]) -> Comment:
        raw_author = c.get("author") or {}
        author = raw_author.get("member") or raw_author
        author_id = author.get("url_token") or (
            str(author.get("id")) if author.get("id") else None)
        return Comment(
            item_key=item_key,
            comment_id=str(c.get("id") or ""),
            parent_id=parent_id,
            author_name=author.get("name"),
            author_id=author_id,
            content=html_to_text(c.get("content") or ""),
            like_count=int(c.get("like_count") or 0),
            published_at=_ts_to_iso(c.get("created_time")),
        )

    async def detail(self, page: Page, urls: List[str],
                     with_comments: bool, comment_limit: int) -> CrawlResult:
        """支持 /question/{qid}/answer/{aid} 与 zhuanlan /p/{id} 两种链接。"""
        await self._ensure_origin(page)
        result = CrawlResult(platform=self.name)
        for url in urls:
            await polite_sleep()
            m_ans = re.search(r"/question/(\d+)/answer/(\d+)", url)
            m_art = re.search(r"/p/(\d+)", url)
            try:
                if m_ans:
                    aid = m_ans.group(2)
                    res = await _fetch(page, f"/api/v4/answers/{aid}"
                                             f"?include={_ANSWER_INCLUDE}")
                    obj = res.get("body") or {}
                    obj["type"] = "answer"
                    obj["id"] = aid
                    if not obj.get("question"):
                        obj["question"] = {"id": m_ans.group(1), "name": ""}
                    item = search_hit_to_item({"object": obj})
                elif m_art:
                    pid = m_art.group(1)
                    res = await _fetch(page, f"/api/v4/articles/{pid}")
                    obj = res.get("body") or {}
                    obj["type"] = "article"
                    obj["id"] = pid
                    item = search_hit_to_item({"object": obj})
                else:
                    result.errors.append(ItemError(url=url, error="无法识别的知乎链接"))
                    continue
                if item:
                    result.items.append(item)
                else:
                    result.errors.append(ItemError(url=url, error="解析为空"))
            except Exception as exc:  # noqa: BLE001
                result.errors.append(ItemError(url=url, error=str(exc)))
        if with_comments and comment_limit:
            await self._attach_comments(page, result, comment_limit)
        return result

    async def creator(self, page: Page, user_id: str, limit: int,
                      with_comments: bool, comment_limit: int) -> CrawlResult:
        """user_id = url_token（主页 URL 里 /people/ 后那串）。"""
        await self._ensure_origin(page)
        result = CrawlResult(platform=self.name)

        res = await _fetch(page, f"/api/v4/members/{user_id}?include={_MEMBER_INCLUDE}")
        member = res.get("body") or {}
        if member.get("url_token") or member.get("id"):
            member.setdefault("url_token", user_id)
            result.profile = profile_from_member(member)

        offset = 0
        while len(result.items) < limit and offset < limit + 40:
            await polite_sleep()
            res = await _fetch(page, f"/api/v4/members/{user_id}/answers"
                                     f"?limit=20&offset={offset}"
                                     f"&include={_ANSWER_INCLUDE}")
            rows = (res.get("body") or {}).get("data") or []
            if not rows:
                break
            for obj in rows:
                if len(result.items) >= limit:
                    break
                obj["type"] = "answer"
                item = search_hit_to_item({"object": obj})
                if item:
                    result.items.append(item)
            offset += 20

        if with_comments and comment_limit:
            await self._attach_comments(page, result, comment_limit)
        return result
