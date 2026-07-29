"""微博。搜索走 s.weibo.com 页面 HTML，账号/评论走 weibo.com 的 /ajax/* 接口。

实测（2026-07-28）：三个口均可达，登录态由 CDP 接管的 Chrome 提供。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from playwright.async_api import Page

from app.browser import goto, polite_sleep
from app.errors import LoginExpiredError, RateLimitError
from app.models import Author, Comment, CrawlResult, Item, ItemError, Profile
from app.platforms.base import BasePlatform

log = logging.getLogger("crawler_sidecar.weibo")

_WEIBO_TIME_FMT = "%a %b %d %H:%M:%S %z %Y"

# 微博搜索最多翻到第 50 页；这里给单次请求兜个上限，别无限翻
_MAX_SEARCH_PAGES = 20


def normalize_weibo_url(url: str) -> str:
    """剥掉查询参数。

    搜索页给的链接带 ?refer_flag=...，该值随请求变化；而 8305 用 source_url
    做去重键，不剥就会把同一条微博反复当成新文档入库。
    """
    if not url:
        return ""
    return url.split("?", 1)[0].split("#", 1)[0]


def parse_weibo_time(raw: str) -> Optional[str]:
    """'Mon Jul 28 22:46:49 +0800 2025' -> '2025-07-28T22:46:49+08:00'。"""
    if not raw:
        return None
    try:
        return datetime.strptime(raw, _WEIBO_TIME_FMT).isoformat()
    except (ValueError, TypeError):
        return None


def mblog_to_item(mblog: Dict[str, Any]) -> Item:
    """一条微博 -> 统一 Item。text_raw 是干净正文，优先于带 HTML 的 text。"""
    user = mblog.get("user") or {}
    uid = str(user.get("id") or "")
    mblogid = mblog.get("mblogid") or ""
    content = mblog.get("text_raw") or mblog.get("text") or ""
    return Item(
        item_key=str(mblog.get("idstr") or mblog.get("id") or ""),
        url=f"https://weibo.com/{uid}/{mblogid}" if uid and mblogid else "",
        title=content[:60],
        content=content,
        author=Author(name=user.get("screen_name"), id=uid or None),
        published_at=parse_weibo_time(mblog.get("created_at") or ""),
        stats={
            "reposts": mblog.get("reposts_count") or 0,
            "comments": mblog.get("comments_count") or 0,
            "attitudes": mblog.get("attitudes_count") or 0,
        },
    )


def profile_from_user(u: Dict[str, Any]) -> Profile:
    uid = str(u.get("id") or u.get("idstr") or "")
    return Profile(
        platform="weibo",
        account_id=uid,
        nickname=u.get("screen_name"),
        avatar_url=u.get("avatar_hd") or u.get("profile_image_url"),
        description=u.get("description"),
        follower_count=u.get("followers_count"),
        following_count=u.get("friends_count"),
        post_count=u.get("statuses_count"),
        verified=u.get("verified"),
        profile_url=f"https://weibo.com/u/{uid}" if uid else None,
    )


_FETCH_JSON = """async ([url]) => {
    const r = await fetch(url, {credentials: 'include'});
    let body = null;
    try { body = await r.json(); } catch (e) { body = null; }
    return {status: r.status, body};
}"""


async def _fetch_json(page: Page, url: str) -> Dict[str, Any]:
    res = await page.evaluate(_FETCH_JSON, [url])
    status = res.get("status")
    if status == 403:
        raise LoginExpiredError("微博返回 403，登录态可能已失效")
    if status == 418 or status == 429:
        raise RateLimitError(f"微博返回 {status}，触发限流")
    return res


class Weibo(BasePlatform):
    name = "weibo"

    async def check_login(self, page: Page) -> bool:
        await goto(page, "https://m.weibo.cn/")
        res = await _fetch_json(page, "/api/config")
        return bool(((res.get("body") or {}).get("data") or {}).get("login"))

    async def search(self, page: Page, keyword: str, limit: int, page_no: int,
                     with_comments: bool, comment_limit: int) -> CrawlResult:
        """搜索页是服务端渲染的 HTML，直接解析卡片。

        ⚠️ 一页只有约 20 条，所以 limit 超过一页时必须继续翻页 —— 早先只读
        page_no 那一页，要 100 条也只给 20 条，还不报错，属于静默少给。
        微博搜索最多到第 50 页，翻到没有新卡片就停。
        """
        result = CrawlResult(platform=self.name)
        seen: set = set()
        pn = page_no
        last_url = ""

        while len(result.items) < limit and pn < page_no + _MAX_SEARCH_PAGES:
            last_url = f"https://s.weibo.com/weibo?q={quote(keyword)}&page={pn}"
            await goto(page, last_url)   # 这页很重，实测偶发 30s 加载不完，goto 会重试
            await polite_sleep()

            raw = await page.evaluate("""() => {
                const out = [];
                const cards = document.querySelectorAll(
                    'div.card-wrap[action-type="feed_list_item"]');
                for (const c of cards) {
                    const mid = c.getAttribute('mid');
                    const txtEl = c.querySelector('p.txt[node-type="feed_list_content_full"]')
                               || c.querySelector('p.txt');
                    const nameEl = c.querySelector('a.name');
                    const timeEl = c.querySelector('div.from a');
                    if (!mid || !txtEl) continue;
                    out.push({
                        mid,
                        text: txtEl.innerText.trim(),
                        author_name: nameEl ? nameEl.innerText.trim() : null,
                        author_href: nameEl ? nameEl.getAttribute('href') : null,
                        url: timeEl ? timeEl.getAttribute('href') : null,
                    });
                }
                return out;
            }""")
            if not raw:
                break                     # 没卡片了（到底 or 被拦），别空转

            before = len(result.items)
            for row in raw:
                if len(result.items) >= limit:
                    break
                mid = str(row["mid"])
                if mid in seen:           # 微博翻页偶有重复卡片
                    continue
                seen.add(mid)
                href = row.get("url") or ""
                if href.startswith("//"):
                    href = "https:" + href
                ahref = row.get("author_href") or ""
                uid = ""
                m = re.search(r"/(?:u/)?(\d{5,})", ahref)
                if m:
                    uid = m.group(1)
                result.items.append(Item(
                    item_key=mid,
                    url=normalize_weibo_url(href),
                    title=(row.get("text") or "")[:60],
                    content=row.get("text") or "",
                    author=Author(name=row.get("author_name"), id=uid or None),
                    published_at=None,  # 搜索卡片只有「今天16:40」这种相对时间，不硬解
                    stats={},
                ))
            if len(result.items) == before:
                break                     # 整页都是重复，再翻也没意义
            pn += 1

        if not result.items:
            result.errors.append(ItemError(
                url=last_url, error="搜索页未解析到卡片 —— 选择器可能失效或被风控拦截"))

        if with_comments and comment_limit:
            await self._attach_comments(page, result, comment_limit)
        return result

    async def _attach_comments(self, page: Page, result: CrawlResult,
                               comment_limit: int) -> None:
        """评论口在 weibo.com 域下，先导航过去再逐条 fetch。"""
        if not result.items:
            return
        await goto(page, "https://weibo.com/")
        for item in result.items:
            await polite_sleep()
            try:
                res = await _fetch_json(
                    page,
                    f"/ajax/statuses/buildComments?is_reload=1&id={item.item_key}"
                    f"&is_show_bulletin=2&count={comment_limit}")
                for c in ((res.get("body") or {}).get("data") or []):
                    result.comments.append(self._to_comment(item.item_key, c, None))
                    for sub in (c.get("comments") or []):
                        if not isinstance(sub, dict):
                            continue
                        result.comments.append(
                            self._to_comment(item.item_key, sub,
                                             str(c.get("idstr") or c.get("id") or "")))
            except Exception as exc:  # noqa: BLE001
                result.errors.append(ItemError(url=item.url, error=f"评论抓取失败: {exc}"))

    @staticmethod
    def _to_comment(item_key: str, c: Dict[str, Any], parent_id: Optional[str]) -> Comment:
        user = c.get("user") or {}
        return Comment(
            item_key=item_key,
            comment_id=str(c.get("idstr") or c.get("id") or ""),
            parent_id=parent_id,
            author_name=user.get("screen_name"),
            author_id=str(user.get("id")) if user.get("id") else None,
            content=c.get("text_raw") or c.get("text") or "",
            like_count=int(c.get("like_counts") or 0),
            published_at=parse_weibo_time(c.get("created_at") or ""),
        )

    async def detail(self, page: Page, urls: List[str],
                     with_comments: bool, comment_limit: int) -> CrawlResult:
        """微博链接形如 weibo.com/{uid}/{mblogid}。"""
        await goto(page, "https://weibo.com/")
        result = CrawlResult(platform=self.name)
        for url in urls:
            await polite_sleep()
            m = re.search(r"weibo\.com/(\d+)/(\w+)", url)
            if not m:
                result.errors.append(ItemError(url=url, error="无法识别的微博链接"))
                continue
            try:
                res = await _fetch_json(page, f"/ajax/statuses/show?id={m.group(2)}")
                body = res.get("body") or {}
                if body.get("idstr") or body.get("id"):
                    result.items.append(mblog_to_item(body))
                else:
                    result.errors.append(ItemError(url=url, error="返回为空"))
            except Exception as exc:  # noqa: BLE001
                result.errors.append(ItemError(url=url, error=str(exc)))
        if with_comments and comment_limit:
            await self._attach_comments(page, result, comment_limit)
        return result

    async def creator(self, page: Page, user_id: str, limit: int,
                      with_comments: bool, comment_limit: int) -> CrawlResult:
        await goto(page, "https://weibo.com/")
        result = CrawlResult(platform=self.name)

        res = await _fetch_json(page, f"/ajax/profile/info?uid={user_id}")
        user = ((res.get("body") or {}).get("data") or {}).get("user") or {}
        if user:
            result.profile = profile_from_user(user)

        page_no = 1
        while len(result.items) < limit and page_no <= 10:
            await polite_sleep()
            res = await _fetch_json(
                page, f"/ajax/statuses/mymblog?uid={user_id}&page={page_no}&feature=0")
            rows = ((res.get("body") or {}).get("data") or {}).get("list") or []
            if not rows:
                break
            for mblog in rows:
                if len(result.items) >= limit:
                    break
                result.items.append(mblog_to_item(mblog))
            page_no += 1

        if with_comments and comment_limit:
            await self._attach_comments(page, result, comment_limit)
        return result
