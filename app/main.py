"""crawler-sidecar FastAPI 入口。只抓取与归一化，不碰数据库。"""
from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.errors import CrawlerError
from app.routes import router

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("crawler_sidecar")


def create_app() -> FastAPI:
    app = FastAPI(title="crawler-sidecar", version="0.1.0")

    @app.exception_handler(CrawlerError)
    async def _crawler_error_handler(_: Request, exc: CrawlerError):
        """把风控异常映射成结构化响应，让 8305 能按 code 分支处理。"""
        return JSONResponse(status_code=exc.http_status,
                            content={"code": exc.code, "detail": str(exc)})

    app.include_router(router)
    from app.platforms import REGISTRY
    log.info("crawler-sidecar ready, platforms=%s", list(REGISTRY))
    return app


app = create_app()
