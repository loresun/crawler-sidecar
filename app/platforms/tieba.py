"""贴吧。

实测（2026-07-28）结构，与常见的 PC 版选择器都不同，逐条记下免得后人再踩：

- 搜索：``/mo/q/search/multsearch`` 返回 ``data.card_list[]``，其中
  ``cardStyle == "thread"`` 的才是帖子；其余是吧推荐（forum）等噪音。
  帖子字段是 ``tid/title/content/create_time/user/post_num/like_num``
  —— 作者字段叫 **user** 不是 author。
- 帖子正文/楼层：PC 页 ``/p/{tid}`` 的 ``.d_post_content`` 等选择器**全部命中 0**
  （页面未服务端渲染正文）；可用的是移动版 ``/mo/q/m?kz={tid}``。
- ⚠️ 平台限制：移动网页版只渲染**前几条**回复，页面上写着「打开贴吧App，
  查看全部 N 条评论」。所以贴吧评论天然只能采到少数几条，不是实现缺陷。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from playwright.async_api import Page

from app.browser import polite_sleep
from app.errors import LoginExpiredError
from app.models import Author, Comment, CrawlResult, Item, ItemError, Profile
from app.platforms.base import BasePlatform

log = logging.getLogger("crawler_sidecar.tieba")

_TAGS = re.compile(r"<[^>]+>")


def _ts_to_iso(ts: Any) -> Optional[str]:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _plain(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    return _TAGS.sub("", text).strip()


_PORTRAIT_RE = re.compile(r"(tb\.\d+\.[0-9a-zA-Z]+\.[0-9a-zA-Z_\-]+)")


def extract_portrait_id(portrait: Any) -> Optional[str]:
    """从 portrait 字段里抠出 ``tb.1.xxx.yyy`` 这段。

    实测搜索结果里的 ``user.portrait`` 是**完整头像 URL**（还带 ?t= 时间戳），
    而 creator 模式要的 account_id 只是其中那一段。
    """
    if not isinstance(portrait, str) or not portrait:
        return None
    m = _PORTRAIT_RE.search(portrait)
    return m.group(1) if m else None


def thread_to_item(t: Dict[str, Any]) -> Item:
    """搜索结果里的一个主题帖 -> Item。列表项无正文时用标题兜底。"""
    tid = str(t.get("tid") or t.get("thread_id") or "")
    user = t.get("user") or t.get("author") or {}
    title = _plain(t.get("title"))
    content = _plain(t.get("content")) or title
    stats: Dict[str, Any] = {}
    if t.get("post_num") is not None:
        stats["reply"] = int(t.get("post_num") or 0)
    if t.get("like_num") is not None:
        stats["like"] = int(t.get("like_num") or 0)
    return Item(
        item_key=tid,
        url=f"https://tieba.baidu.com/p/{tid}" if tid else "",
        title=title,
        content=content,
        # 实测 user 里的主键叫 user_id（不是 id），portrait 是完整 URL，
        # 其中的 tb.1.xxx.yyy 段才是 creator 模式要用的 account_id
        author=Author(name=user.get("show_nickname") or user.get("user_name")
                      or user.get("name_show") or user.get("name"),
                      id=extract_portrait_id(user.get("portrait"))
                      or (str(user.get("user_id")) if user.get("user_id") else None)),
        published_at=_ts_to_iso(t.get("create_time") or t.get("time")),
        stats=stats,
    )


def profile_from_panel(d: Dict[str, Any], portrait: str) -> Profile:
    extra: Dict[str, Any] = {}
    if d.get("tb_age") is not None:
        extra["tb_age"] = d.get("tb_age")
    return Profile(
        platform="tieba",
        account_id=portrait,
        nickname=d.get("show_nickname") or d.get("name_show") or d.get("name"),
        avatar_url=(f"https://himg.bdimg.com/sys/portrait/item/{d.get('portrait')}"
                    if d.get("portrait") else None),
        description=None,
        follower_count=None,      # 贴吧面板不给粉丝数，留 None 而非 0
        following_count=None,
        post_count=d.get("post_num"),
        verified=None,
        profile_url=f"https://tieba.baidu.com/home/main?id={portrait}",
        extra=extra,
    )


_FETCH_JSON = """async ([url]) => {
    const r = await fetch(url, {credentials: 'include'});
    let body = null;
    try { body = await r.json(); } catch (e) { body = null; }
    return {status: r.status, body};
}"""

# 移动版帖子页的楼层抽取。
#
# ⚠️ 选择器是反查「已知回复文本所在元素」定出来的，不要凭印象改：
#    楼层 = li.post_list_item（实测一页 30 个），正文在内部 div.content，
#    楼主那条的 content 带 lz 属性。
#    早先用 div[class*="post"] 会匹配到页面底部的「发表回复」表单，
#    抓回来全是「发布 / 下载手机贴吧」这类垃圾。
_EXTRACT_FLOORS = """(limit) => {
    const nodes = Array.from(document.querySelectorAll('li.post_list_item'));
    const out = [];
    for (const el of nodes) {
        const c = el.querySelector('div.content');
        const text = c ? (c.innerText || '').trim() : '';
        if (!text) continue;
        const authorEl = el.querySelector('a[href*="/home/main"], .p_author_name, .author');
        out.push({
            id: el.getAttribute('pid') || el.getAttribute('data-pid') || null,
            author: authorEl ? authorEl.innerText.trim() : null,
            is_op: c.hasAttribute('lz'),
            text: text.slice(0, 4000),
        });
        if (out.length >= limit + 1) break;
    }
    return out;
}"""


async def _fetch(page: Page, url: str) -> Dict[str, Any]:
    res = await page.evaluate(_FETCH_JSON, [url])
    if res.get("status") in (401, 403):
        raise LoginExpiredError(f"贴吧返回 {res.get('status')}，登录态可能已失效")
    return res


class Tieba(BasePlatform):
    name = "tieba"

    async def _ensure_origin(self, page: Page) -> None:
        if "tieba.baidu.com" not in (page.url or ""):
            await page.goto("https://tieba.baidu.com/", wait_until="domcontentloaded")

    async def check_login(self, page: Page) -> bool:
        await self._ensure_origin(page)
        try:
            res = await _fetch(page, "/f/user/json_userinfo")
        except LoginExpiredError:
            return False
        return bool(((res.get("body") or {}).get("data") or {}).get("user_portrait"))

    async def _portrait(self, page: Page) -> Optional[str]:
        res = await _fetch(page, "/f/user/json_userinfo")
        return ((res.get("body") or {}).get("data") or {}).get("user_portrait")

    async def search(self, page: Page, keyword: str, limit: int, page_no: int,
                     with_comments: bool, comment_limit: int) -> CrawlResult:
        await self._ensure_origin(page)
        result = CrawlResult(platform=self.name)
        pn = page_no
        seen_styles: set = set()

        while len(result.items) < limit and pn < page_no + 5:
            res = await _fetch(page, f"/mo/q/search/multsearch?word={quote(keyword)}"
                                     f"&pn={pn}&rn=20")
            cards = ((res.get("body") or {}).get("data") or {}).get("card_list") or []
            if not cards:
                break
            before = len(result.items)
            for card in cards:
                if len(result.items) >= limit:
                    break
                seen_styles.add(str(card.get("cardStyle")))
                if card.get("cardStyle") != "thread":
                    continue        # forum 推荐等噪音卡片
                item = thread_to_item(card.get("data") or {})
                if item.item_key:
                    result.items.append(item)
            if len(result.items) == before:
                break
            pn += 1
            if len(result.items) < limit:
                await polite_sleep()

        if not result.items:
            result.errors.append(ItemError(
                url=None,
                error=f"未解析到主题帖，本页 cardStyle={sorted(seen_styles) or '空'}"))
        if with_comments and comment_limit:
            await self._attach_comments(page, result, comment_limit)
        return result

    async def _attach_comments(self, page: Page, result: CrawlResult,
                               comment_limit: int) -> None:
        """贴吧的「评论」= 帖子里的楼层回复。

        走移动版帖子页；网页版只渲染前几条，拿不到全部（平台限制，见模块注释）。
        """
        for item in result.items:
            if not item.item_key:
                continue
            await polite_sleep()
            try:
                await page.goto(f"https://tieba.baidu.com/mo/q/m?kz={item.item_key}&pn=1",
                                wait_until="domcontentloaded")
                floors = await page.evaluate(_EXTRACT_FLOORS, comment_limit)
                # 第 1 层是楼主正文，不算评论
                for idx, f in enumerate(floors[1:], start=1):
                    text = (f.get("text") or "").strip()
                    if not text:
                        continue
                    result.comments.append(Comment(
                        item_key=item.item_key,
                        comment_id=str(f.get("id") or f"{item.item_key}_f{idx}"),
                        parent_id=None,
                        author_name=f.get("author"),
                        author_id=None,
                        content=text,
                        like_count=0,
                        published_at=None,
                    ))
            except Exception as exc:  # noqa: BLE001
                result.errors.append(ItemError(url=item.url, error=f"楼层抓取失败: {exc}"))

    async def detail(self, page: Page, urls: List[str],
                     with_comments: bool, comment_limit: int) -> CrawlResult:
        await self._ensure_origin(page)
        result = CrawlResult(platform=self.name)
        for url in urls:
            await polite_sleep()
            m = re.search(r"/p/(\d+)|kz=(\d+)", url)
            if not m:
                result.errors.append(ItemError(url=url, error="无法识别的贴吧链接"))
                continue
            tid = m.group(1) or m.group(2)
            try:
                await page.goto(f"https://tieba.baidu.com/mo/q/m?kz={tid}&pn=1",
                                wait_until="domcontentloaded")
                floors = await page.evaluate(_EXTRACT_FLOORS, 1)
                first = floors[0] if floors else {}
                title = (await page.title() or "").replace("-百度贴吧", "").strip()
                result.items.append(Item(
                    item_key=tid,
                    url=f"https://tieba.baidu.com/p/{tid}",
                    title=title,
                    content=(first.get("text") or title or ""),
                    author=Author(name=first.get("author")),
                ))
            except Exception as exc:  # noqa: BLE001
                result.errors.append(ItemError(url=url, error=str(exc)))
        if with_comments and comment_limit:
            await self._attach_comments(page, result, comment_limit)
        return result

    async def creator(self, page: Page, user_id: str, limit: int,
                      with_comments: bool, comment_limit: int) -> CrawlResult:
        """user_id = portrait（形如 tb.1.xxxx.yyyy）。"""
        await self._ensure_origin(page)
        result = CrawlResult(platform=self.name)

        res = await _fetch(page, f"/home/get/panel?id={user_id}")
        data = (res.get("body") or {}).get("data") or {}
        if data:
            result.profile = profile_from_panel(data, user_id)

        pn = 1
        while len(result.items) < limit and pn <= 5:
            await polite_sleep()
            res = await _fetch(page, f"/home/get/getthread?id={user_id}"
                                     f"&pn={pn}&has_more=1")
            d = (res.get("body") or {}).get("data") or {}
            rows = d.get("thread_list") or []
            if not rows:
                break
            for t in rows:
                if len(result.items) >= limit:
                    break
                item = thread_to_item(t)
                if item.item_key:
                    result.items.append(item)
            if not d.get("has_more"):
                break
            pn += 1

        if with_comments and comment_limit:
            await self._attach_comments(page, result, comment_limit)
        return result
