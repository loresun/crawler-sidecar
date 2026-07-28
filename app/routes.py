"""HTTP 契约层。平台实现从 registry 取，路由本身不含平台逻辑。"""
from __future__ import annotations

from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.browser import get_page
from app.models import CrawlResult
from app.platforms import REGISTRY

router = APIRouter()


class SearchReq(BaseModel):
    keyword: str
    limit: int = Field(20, ge=1, le=50)
    page: int = Field(1, ge=1)
    with_comments: bool = True
    comment_limit: int = Field(20, ge=0, le=100)


class DetailReq(BaseModel):
    urls: List[str]
    with_comments: bool = True
    comment_limit: int = Field(20, ge=0, le=100)


class CreatorReq(BaseModel):
    user_id: str
    limit: int = Field(20, ge=1, le=50)
    with_comments: bool = True
    comment_limit: int = Field(20, ge=0, le=100)


def _platform(name: str):
    impl = REGISTRY.get(name)
    if impl is None:
        raise HTTPException(404, f"未知平台: {name}（可用: {', '.join(REGISTRY)}）")
    return impl


@router.post("/crawl/{platform}/search", response_model=CrawlResult)
async def search(platform: str, req: SearchReq) -> CrawlResult:
    impl = _platform(platform)
    async with get_page() as page:
        return await impl.search(page, req.keyword, req.limit, req.page,
                                 req.with_comments, req.comment_limit)


@router.post("/crawl/{platform}/detail", response_model=CrawlResult)
async def detail(platform: str, req: DetailReq) -> CrawlResult:
    impl = _platform(platform)
    async with get_page() as page:
        return await impl.detail(page, req.urls, req.with_comments, req.comment_limit)


@router.post("/crawl/{platform}/creator", response_model=CrawlResult)
async def creator(platform: str, req: CreatorReq) -> CrawlResult:
    impl = _platform(platform)
    async with get_page() as page:
        return await impl.creator(page, req.user_id, req.limit,
                                  req.with_comments, req.comment_limit)


@router.get("/healthz")
async def healthz() -> Dict[str, Any]:
    """浏览器是否连得上 + 各平台登录态。8305 靠这个判断能不能派活。"""
    out: Dict[str, Any] = {"ok": False, "browser_connected": False, "platforms": {}}
    try:
        async with get_page() as page:
            out["browser_connected"] = True
            for name, impl in REGISTRY.items():
                try:
                    out["platforms"][name] = {"logged_in": await impl.check_login(page)}
                except Exception as exc:  # noqa: BLE001
                    out["platforms"][name] = {"logged_in": False, "error": str(exc)[:200]}
        out["ok"] = True
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)[:300]
    return out
