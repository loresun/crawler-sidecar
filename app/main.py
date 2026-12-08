"""crawler-sidecar FastAPI 入口。只抓取与归一化，不碰数据库。"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

_KIT_PYTHON = Path("/Users/sun/codebase/projects/local-service-kit/python")
if _KIT_PYTHON.is_dir() and str(_KIT_PYTHON) not in sys.path:
    sys.path.insert(0, str(_KIT_PYTHON))

from local_service_kit.perf import attach_perf_middlewares  # noqa: E402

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

    @app.on_event("startup")
    async def _start_scheduler() -> None:
        """独立模式才起定时采集；边车模式下调度归 8305。"""
        try:
            from app import scheduler
            scheduler.start()
        except Exception as exc:  # noqa: BLE001
            # 调度起不来不能连累采集主业
            log.warning("定时调度启动失败（采集不受影响）: %s", exc)

    app.include_router(router)
    attach_perf_middlewares(app)
    from app.platforms import REGISTRY
    log.info("crawler-sidecar ready, platforms=%s", list(REGISTRY))
    return app


app = create_app()
