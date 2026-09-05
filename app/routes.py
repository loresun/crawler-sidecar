"""HTTP 契约层。平台实现从 registry 取，路由本身不含平台逻辑。"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from app.browser import get_page
from app.config import get_settings
from app.models import CrawlResult
from app.platforms import REGISTRY

log = logging.getLogger("crawler_sidecar.routes")
router = APIRouter()


class SearchReq(BaseModel):
    keyword: str
    limit: int = Field(20, ge=1, le=200)
    page: int = Field(1, ge=1)
    with_comments: bool = True
    comment_limit: int = Field(20, ge=0, le=100)


class DetailReq(BaseModel):
    urls: List[str]
    with_comments: bool = True
    comment_limit: int = Field(20, ge=0, le=100)


class CreatorReq(BaseModel):
    user_id: str
    limit: int = Field(20, ge=1, le=200)
    with_comments: bool = True
    comment_limit: int = Field(20, ge=0, le=100)


def _platform(name: str):
    impl = REGISTRY.get(name)
    if impl is None:
        raise HTTPException(404, f"未知平台: {name}（可用: {', '.join(REGISTRY)}）")
    return impl


def _maybe_store(result: CrawlResult, keyword: Optional[str] = None) -> None:
    """独立模式下顺手落本地库；边车模式什么都不做（由 8305 入库）。

    落库失败不能让采集结果丢掉 —— 已经抓回来的内容照常返回给调用方。
    """
    if not get_settings().standalone:
        return
    try:
        from app import store
        store.save_result(result.model_dump(), keyword=keyword)
    except Exception as exc:  # noqa: BLE001
        log.warning("独立库落库失败（采集结果照常返回）: %s", exc)


@router.post("/crawl/{platform}/search", response_model=CrawlResult)
async def search(platform: str, req: SearchReq) -> CrawlResult:
    impl = _platform(platform)
    async with get_page() as page:
        res = await impl.search(page, req.keyword, req.limit, req.page,
                                req.with_comments, req.comment_limit)
    _maybe_store(res, req.keyword)
    return res


@router.post("/crawl/{platform}/detail", response_model=CrawlResult)
async def detail(platform: str, req: DetailReq) -> CrawlResult:
    impl = _platform(platform)
    async with get_page() as page:
        res = await impl.detail(page, req.urls, req.with_comments, req.comment_limit)
    _maybe_store(res)
    return res


@router.post("/crawl/{platform}/creator", response_model=CrawlResult)
async def creator(platform: str, req: CreatorReq) -> CrawlResult:
    impl = _platform(platform)
    async with get_page() as page:
        res = await impl.creator(page, req.user_id, req.limit,
                                 req.with_comments, req.comment_limit)
    _maybe_store(res)
    return res


# ---------------- 独立模式的数据接口（给自带界面用）----------------

def _require_standalone() -> None:
    if not get_settings().standalone:
        raise HTTPException(
            409, "当前是边车模式，数据存在 8305。设 CRAWLER_STANDALONE=1 启用独立模式")


@router.get("/api/stats")
async def api_stats() -> Dict[str, Any]:
    _require_standalone()
    from app import store
    s = store.stats()
    s["standalone"] = True
    return s


@router.get("/api/documents")
async def api_documents(platform: Optional[str] = None, keyword: Optional[str] = None,
                        limit: int = 20, offset: int = 0) -> Dict[str, Any]:
    _require_standalone()
    from app import store
    return store.list_documents(platform=platform, keyword=keyword,
                                limit=max(1, min(limit, 100)), offset=max(0, offset))


@router.get("/api/documents/{doc_id}")
async def api_document(doc_id: int) -> Dict[str, Any]:
    _require_standalone()
    from app import store
    doc = store.get_document(doc_id)
    if not doc:
        raise HTTPException(404, f"未找到文档 {doc_id}")
    return doc


@router.get("/api/accounts")
async def api_accounts(platform: Optional[str] = None) -> Dict[str, Any]:
    _require_standalone()
    from app import store
    return {"accounts": store.list_accounts(platform)}


# ---------------- 定时采集（仅独立模式）----------------

class ScheduleReq(BaseModel):
    name: str
    cron: str = Field(..., description="标准 5 段 cron：分 时 日 月 周")
    mode: str = Field("search", pattern="^(search|creator)$")
    platforms: List[str]
    targets: List[str]
    enabled: bool = True
    limit: int = Field(20, ge=1, le=200)
    with_comments: bool = True
    comment_limit: int = Field(20, ge=0, le=100)


@router.get("/api/schedules")
async def api_schedules() -> Dict[str, Any]:
    _require_standalone()
    from app import scheduler
    return {"schedules": scheduler.list_schedules(), "jobs": scheduler.jobs_info()}


@router.post("/api/schedules")
async def api_schedule_create(req: ScheduleReq) -> Dict[str, Any]:
    _require_standalone()
    from app import scheduler
    try:
        return scheduler.create_schedule(req.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.put("/api/schedules/{sid}")
async def api_schedule_update(sid: int, req: ScheduleReq) -> Dict[str, Any]:
    _require_standalone()
    from app import scheduler
    try:
        out = scheduler.update_schedule(sid, req.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if out is None:
        raise HTTPException(404, f"未找到规则 {sid}")
    return out


@router.delete("/api/schedules/{sid}")
async def api_schedule_delete(sid: int) -> Dict[str, Any]:
    _require_standalone()
    from app import scheduler
    if not scheduler.delete_schedule(sid):
        raise HTTPException(404, f"未找到规则 {sid}")
    return {"ok": True}


@router.post("/api/schedules/{sid}/run")
async def api_schedule_run(sid: int) -> Dict[str, Any]:
    """立即跑一次，不等 cron。"""
    _require_standalone()
    from app import scheduler
    try:
        return await scheduler.run_schedule(sid)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc


_WEBUI_DIR = Path(__file__).resolve().parent / "webui"
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


@router.get("/llms.txt", response_class=FileResponse)
async def llms_txt() -> FileResponse:
    """服务自描述文档，供 LLM/审计工具发现本服务的接口与踩坑。"""
    return FileResponse(_PROJECT_ROOT / "llms.txt", media_type="text/plain")


@router.get("/", response_class=HTMLResponse)
async def webui() -> str:
    """自带界面。零外部依赖的单文件页面，随项目一起分发。"""
    return (_WEBUI_DIR / "index.html").read_text(encoding="utf-8")


@router.get("/manual", response_class=HTMLResponse)
async def manual() -> str:
    """使用手册。跟着项目走，拿到代码的人不用另找文档。"""
    return (_WEBUI_DIR / "manual.html").read_text(encoding="utf-8")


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
