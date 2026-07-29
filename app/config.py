"""运行配置 —— 纯 os.getenv + 极简 .env 加载（对齐 f2-sidecar）。"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    env_path = _PROJECT_ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


class Settings:
    def __init__(self) -> None:
        _load_dotenv()
        self.host: str = os.getenv("CRAWLER_SIDECAR_HOST", "127.0.0.1")
        self.port: int = int(os.getenv("CRAWLER_SIDECAR_PORT", "8313"))
        self.reload: bool = os.getenv("CRAWLER_SIDECAR_RELOAD", "0") in ("1", "true", "True")
        self.cdp_url: str = os.getenv("CRAWLER_CDP_URL", "http://127.0.0.1:9222")
        self.max_concurrency: int = int(os.getenv("CRAWLER_MAX_CONCURRENCY", "2"))
        self.min_sleep: float = float(os.getenv("CRAWLER_MIN_SLEEP", "0.8"))
        self.max_sleep: float = float(os.getenv("CRAWLER_MAX_SLEEP", "2.5"))
        self.nav_timeout_ms: int = int(os.getenv("CRAWLER_NAV_TIMEOUT_MS", "30000"))
        # CDP 握手要枚举全部 target，用户那个 Chrome 常开几十个标签，给宽点
        self.cdp_timeout_ms: int = int(os.getenv("CRAWLER_CDP_TIMEOUT_MS", "60000"))
        # 独立模式：抓完自己存进本地库，并开放自带界面。
        # 关着（默认）就是纯边车 —— 只抓不存，结果交给 8305 入库。
        self.standalone: bool = os.getenv("CRAWLER_STANDALONE", "0") in ("1", "true", "True")
        # 独立模式落哪种库：sqlite（默认，零依赖可分发）/ mysql（接现成实例）
        self.db_backend: str = os.getenv("CRAWLER_DB_BACKEND", "sqlite").lower()
        self.sqlite_path: str = os.getenv(
            "CRAWLER_SQLITE_PATH", str(_PROJECT_ROOT / "data" / "crawler.db"))
        # MySQL 连接参数（仅 db_backend=mysql 时用到；pymysql 是可选依赖）
        self.mysql_host: str = os.getenv("CRAWLER_MYSQL_HOST", "127.0.0.1")
        self.mysql_port: int = int(os.getenv("CRAWLER_MYSQL_PORT", "3306"))
        self.mysql_user: str = os.getenv("CRAWLER_MYSQL_USER", "root")
        self.mysql_password: str = os.getenv("CRAWLER_MYSQL_PASSWORD", "")
        self.mysql_db: str = os.getenv("CRAWLER_MYSQL_DB", "crawler")
        self.mysql_charset: str = os.getenv("CRAWLER_MYSQL_CHARSET", "utf8mb4")

    def db_identity(self) -> str:
        """当前库的唯一标识 —— 换库要重新建表，靠这个判断。"""
        if self.db_backend == "mysql":
            return f"mysql://{self.mysql_host}:{self.mysql_port}/{self.mysql_db}"
        return f"sqlite://{self.sqlite_path}"


@lru_cache
def get_settings() -> Settings:
    return Settings()
