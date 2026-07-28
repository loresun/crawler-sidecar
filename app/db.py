"""独立模式的存储后端 —— SQLite 或 MySQL，二选一。

为什么两种都要：
  - **SQLite**（默认）：零依赖，整个项目拷走就能跑，是「可分发」的关键
  - **MySQL**：已经有实例的场景（比如跟 8305 共处一台机器，或多实例共享一份数据）

对上层（store.py）完全透明：SQL 一律用 ``?`` 占位符和 SQLite 方言写，
本模块负责翻译成 MySQL 的 ``%s``；只有建表 DDL 和 upsert 子句需要上层按方言取。

pymysql 是**可选依赖** —— 不装也不影响 SQLite 模式，只有真选了 mysql 才 import。
"""
from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from app.config import get_settings

log = logging.getLogger("crawler_sidecar.db")

SQLITE = "sqlite"
MYSQL = "mysql"


def backend() -> str:
    b = get_settings().db_backend
    return MYSQL if b == MYSQL else SQLITE


def is_mysql() -> bool:
    return backend() == MYSQL


# ---------------------------------------------------------------- 连接封装

class _Cursor:
    """把 sqlite3 与 pymysql 的游标统一成「返回 dict 列表」。"""

    def __init__(self, raw, mysql: bool):
        self._raw = raw
        self._mysql = mysql

    def fetchone(self) -> Optional[Dict[str, Any]]:
        row = self._raw.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._raw.fetchall()]

    @property
    def lastrowid(self) -> int:
        return int(self._raw.lastrowid or 0)


class Conn:
    """统一连接。上层只管写 ``?`` 占位符，翻译在这里。"""

    def __init__(self, raw, mysql: bool):
        self._raw = raw
        self._mysql = mysql

    def execute(self, sql: str, params: Sequence[Any] = ()) -> _Cursor:
        if self._mysql:
            sql = _to_mysql_placeholders(sql)
            cur = self._raw.cursor()
            cur.execute(sql, tuple(params))
            return _Cursor(cur, True)
        return _Cursor(self._raw.execute(sql, tuple(params)), False)

    def commit(self) -> None:
        self._raw.commit()

    def close(self) -> None:
        try:
            self._raw.close()
        except Exception:  # noqa: BLE001
            pass


# 只替换占位符的 ?，不碰字符串字面量里的问号
_Q = re.compile(r"\?(?=(?:[^']*'[^']*')*[^']*$)")


def _to_mysql_placeholders(sql: str) -> str:
    return _Q.sub("%s", sql)


_inited: Optional[str] = None


def reset_cache() -> None:
    """换库后要重新建表。"""
    global _inited
    _inited = None


def connect() -> Conn:
    """开一个连接，首次使用时顺带建表。"""
    s = get_settings()
    mysql = is_mysql()
    global _inited
    identity = s.db_identity()
    need_init = _inited != identity

    if mysql:
        try:
            import pymysql
            from pymysql.cursors import DictCursor
        except ImportError as exc:  # pragma: no cover - 取决于是否装了可选依赖
            raise RuntimeError(
                "CRAWLER_DB_BACKEND=mysql 需要 pymysql，请先 pip install pymysql"
            ) from exc
        raw = pymysql.connect(
            host=s.mysql_host, port=s.mysql_port, user=s.mysql_user,
            password=s.mysql_password, database=s.mysql_db,
            charset=s.mysql_charset, cursorclass=DictCursor, autocommit=False)
        conn = Conn(raw, True)
    else:
        Path(s.sqlite_path).parent.mkdir(parents=True, exist_ok=True)
        raw = sqlite3.connect(s.sqlite_path, timeout=15)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA journal_mode=WAL")   # 读写并发不打架
        conn = Conn(raw, False)

    if need_init:
        for sql in ddl():
            try:
                conn.execute(sql)
            except Exception as exc:  # noqa: BLE001
                # MySQL 不支持 CREATE INDEX IF NOT EXISTS，索引已写进建表语句里
                if "INDEX" not in sql.upper():
                    raise
                log.debug("跳过索引语句: %s", exc)
        conn.commit()
        _inited = identity
        log.info("独立库就绪: %s", identity)
    return conn


# ---------------------------------------------------------------- 方言

def ddl() -> Iterable[str]:
    return _DDL_MYSQL if is_mysql() else _DDL_SQLITE


def upsert_suffix(table: str, conflict_cols: str, updates: Dict[str, str]) -> str:
    """拼 upsert 的冲突处理子句。

    ``updates`` 的值用两个中性占位写法，本函数翻成各自方言：
      ``EXCLUDED.列`` —— 本次要写入的值   MySQL: VALUES(列)   SQLite: excluded.列
      ``TABLE.列``    —— 表里已有的值     MySQL: 列           SQLite: 表名.列

    例：``{"doc_id": "COALESCE(EXCLUDED.doc_id, TABLE.doc_id)"}``
    """
    if is_mysql():
        body = ", ".join(f"{col}={_mysql_expr(expr)}" for col, expr in updates.items())
        return f" ON DUPLICATE KEY UPDATE {body}"
    body = ", ".join(f"{col}={_sqlite_expr(expr, table)}" for col, expr in updates.items())
    return f" ON CONFLICT({conflict_cols}) DO UPDATE SET {body}"


def _mysql_expr(expr: str) -> str:
    expr = re.sub(r"EXCLUDED\.(\w+)", r"VALUES(\1)", expr)
    return re.sub(r"TABLE\.(\w+)", r"\1", expr)


def _sqlite_expr(expr: str, table: str) -> str:
    expr = re.sub(r"EXCLUDED\.(\w+)", r"excluded.\1", expr)
    return re.sub(r"TABLE\.(\w+)", rf"{table}.\1", expr)


def now_sql() -> str:
    return "NOW()" if is_mysql() else "CURRENT_TIMESTAMP"


_DDL_SQLITE = (
    """
    CREATE TABLE IF NOT EXISTS crawler_documents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL,
        item_key TEXT NOT NULL,
        url TEXT NOT NULL UNIQUE,
        title TEXT,
        content TEXT,
        author_name TEXT,
        author_id TEXT,
        published_at TEXT,
        stats_json TEXT,
        keyword TEXT,
        word_count INTEGER DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS crawler_comments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        platform TEXT NOT NULL,
        item_key TEXT NOT NULL,
        doc_id INTEGER,
        comment_id TEXT NOT NULL,
        parent_id TEXT,
        author_name TEXT,
        author_id TEXT,
        content TEXT,
        like_count INTEGER DEFAULT 0,
        published_at TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (platform, comment_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS crawler_accounts (
        platform TEXT NOT NULL,
        account_id TEXT NOT NULL,
        nickname TEXT,
        avatar_url TEXT,
        description TEXT,
        follower_count INTEGER,
        following_count INTEGER,
        post_count INTEGER,
        verified INTEGER,
        profile_url TEXT,
        extra_json TEXT,
        last_synced_at TIMESTAMP,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (platform, account_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS crawler_schedules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        cron TEXT NOT NULL,
        mode TEXT NOT NULL DEFAULT 'search',
        platforms TEXT NOT NULL,
        targets TEXT NOT NULL,
        limit_n INTEGER NOT NULL DEFAULT 20,
        with_comments INTEGER NOT NULL DEFAULT 1,
        comment_limit INTEGER NOT NULL DEFAULT 20,
        last_run_at TIMESTAMP,
        last_status TEXT,
        last_saved INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_doc_platform ON crawler_documents(platform, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_cmt_doc ON crawler_comments(doc_id)",
    "CREATE INDEX IF NOT EXISTS idx_cmt_item ON crawler_comments(platform, item_key)",
)

_DDL_MYSQL = (
    """
    CREATE TABLE IF NOT EXISTS crawler_documents (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        platform VARCHAR(32) NOT NULL,
        item_key VARCHAR(128) NOT NULL,
        url VARCHAR(768) NOT NULL,
        title VARCHAR(512),
        content LONGTEXT,
        author_name VARCHAR(255),
        author_id VARCHAR(128),
        published_at VARCHAR(100),
        stats_json JSON,
        keyword VARCHAR(255),
        word_count INT DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        UNIQUE KEY uk_doc_url (url),
        KEY idx_doc_platform (platform, id)
    ) DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crawler_comments (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        platform VARCHAR(32) NOT NULL,
        item_key VARCHAR(128) NOT NULL,
        doc_id BIGINT NULL,
        comment_id VARCHAR(128) NOT NULL,
        parent_id VARCHAR(128) NULL,
        author_name VARCHAR(128),
        author_id VARCHAR(128),
        content TEXT,
        like_count INT DEFAULT 0,
        published_at VARCHAR(100),
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY uk_cmt (platform, comment_id),
        KEY idx_cmt_doc (doc_id),
        KEY idx_cmt_item (platform, item_key)
    ) DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crawler_accounts (
        platform VARCHAR(32) NOT NULL,
        account_id VARCHAR(128) NOT NULL,
        nickname VARCHAR(255),
        avatar_url VARCHAR(512),
        description TEXT,
        follower_count INT NULL,
        following_count INT NULL,
        post_count INT NULL,
        verified TINYINT NULL,
        profile_url VARCHAR(512),
        extra_json JSON,
        last_synced_at TIMESTAMP NULL DEFAULT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (platform, account_id)
    ) DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crawler_schedules (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        name VARCHAR(128) NOT NULL,
        enabled TINYINT NOT NULL DEFAULT 1,
        cron VARCHAR(64) NOT NULL,
        mode VARCHAR(16) NOT NULL DEFAULT 'search',
        platforms JSON NOT NULL,
        targets JSON NOT NULL,
        limit_n INT NOT NULL DEFAULT 20,
        with_comments TINYINT NOT NULL DEFAULT 1,
        comment_limit INT NOT NULL DEFAULT 20,
        last_run_at TIMESTAMP NULL DEFAULT NULL,
        last_status VARCHAR(255),
        last_saved INT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    ) DEFAULT CHARSET=utf8mb4
    """,
)
