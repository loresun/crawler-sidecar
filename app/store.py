"""自带的 SQLite 存储 —— 让 sidecar 能独立成一个完整产品。

设计意图：这个项目要能整体分发出去。别人拿到它，配一个 SQLite 路径，就有
「采集 + 存储 + 界面」的闭环，不需要 8305、不需要 MySQL。

所以这里**刻意不复用 8305 的任何代码**（那边是 MySQL/SQLite 双方言 + 事件总线 +
向量化）。这份重复是可分发性的代价，是有意的。

两种运行形态：
  - 边车模式（STANDALONE=0，默认）：只抓不存，结果交给 8305 入库
  - 独立模式（STANDALONE=1）：抓完自己存进本地 SQLite，配自带界面
"""
from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import get_settings

log = logging.getLogger("crawler_sidecar.store")

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS documents (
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
    CREATE TABLE IF NOT EXISTS comments (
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
    CREATE TABLE IF NOT EXISTS accounts (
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
    "CREATE INDEX IF NOT EXISTS idx_doc_platform ON documents(platform, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_cmt_doc ON comments(doc_id)",
    "CREATE INDEX IF NOT EXISTS idx_cmt_item ON comments(platform, item_key)",
)

_inited_path: Optional[str] = None


def db_path() -> str:
    return get_settings().sqlite_path


def _connect() -> sqlite3.Connection:
    """每次开一个连接。SQLite 单文件、并发量小，够用且不必管连接池生命周期。"""
    path = db_path()
    global _inited_path
    if _inited_path != path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")   # 读写并发不打架
    if _inited_path != path:
        for sql in _DDL:
            conn.execute(sql)
        conn.commit()
        _inited_path = path
        log.info("独立库就绪: %s", path)
    return conn


def reset_cache() -> None:
    """路径变了要重新建表。"""
    global _inited_path
    _inited_path = None


# ---------------- 写 ----------------

def save_result(result: Dict[str, Any], *, keyword: Optional[str] = None) -> Dict[str, Any]:
    """把一次采集结果整体落库。

    去重键是 url（与 8305 用 source_url 去重同义），重复采集只更新不新增。
    正文写失败时评论仍然落库（doc_id 留空），与 8305 侧行为一致。
    """
    out = {"total": 0, "saved": 0, "updated": 0, "skipped": 0,
           "comments_saved": 0, "account_saved": False, "errors": 0}
    platform = result.get("platform") or ""
    items = result.get("items") or []
    out["total"] = len(items)
    doc_id_by_item: Dict[str, int] = {}

    conn = _connect()
    try:
        for it in items:
            url = (it.get("url") or "").strip()
            item_key = str(it.get("item_key") or "")
            if not url:
                out["skipped"] += 1
                continue
            author = it.get("author") or {}
            content = it.get("content") or ""
            row = conn.execute("SELECT id FROM documents WHERE url = ?", (url,)).fetchone()
            payload = (
                platform, item_key, url, it.get("title") or content[:60] or url,
                content, author.get("name"), author.get("id"),
                it.get("published_at"),
                json.dumps(it.get("stats") or {}, ensure_ascii=False),
                keyword, len(content),
            )
            if row:
                conn.execute(
                    "UPDATE documents SET platform=?, item_key=?, url=?, title=?, "
                    "content=?, author_name=?, author_id=?, published_at=?, "
                    "stats_json=?, keyword=?, word_count=?, "
                    "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (*payload, row["id"]))
                doc_id_by_item[item_key] = int(row["id"])
                out["updated"] += 1
            else:
                cur = conn.execute(
                    "INSERT INTO documents (platform, item_key, url, title, content, "
                    "author_name, author_id, published_at, stats_json, keyword, word_count) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)", payload)
                doc_id_by_item[item_key] = int(cur.lastrowid)
                out["saved"] += 1

        for c in (result.get("comments") or []):
            item_key = str(c.get("item_key") or "")
            comment_id = str(c.get("comment_id") or "")
            if not item_key or not comment_id:
                continue
            conn.execute(
                "INSERT INTO comments (platform, item_key, doc_id, comment_id, "
                "parent_id, author_name, author_id, content, like_count, published_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(platform, comment_id) DO UPDATE SET "
                "doc_id=COALESCE(excluded.doc_id, comments.doc_id), "
                "content=excluded.content, like_count=excluded.like_count, "
                "parent_id=excluded.parent_id",
                (platform, item_key, doc_id_by_item.get(item_key), comment_id,
                 c.get("parent_id"), c.get("author_name"), c.get("author_id"),
                 c.get("content") or "", int(c.get("like_count") or 0),
                 c.get("published_at")))
            out["comments_saved"] += 1

        prof = result.get("profile")
        if prof and prof.get("account_id"):
            conn.execute(
                "INSERT INTO accounts (platform, account_id, nickname, avatar_url, "
                "description, follower_count, following_count, post_count, verified, "
                "profile_url, extra_json, last_synced_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP) "
                "ON CONFLICT(platform, account_id) DO UPDATE SET "
                "nickname=excluded.nickname, avatar_url=excluded.avatar_url, "
                "description=excluded.description, follower_count=excluded.follower_count, "
                "following_count=excluded.following_count, post_count=excluded.post_count, "
                "verified=excluded.verified, profile_url=excluded.profile_url, "
                "extra_json=excluded.extra_json, last_synced_at=CURRENT_TIMESTAMP",
                (prof.get("platform") or platform, prof.get("account_id"),
                 prof.get("nickname"), prof.get("avatar_url"), prof.get("description"),
                 prof.get("follower_count"), prof.get("following_count"),
                 prof.get("post_count"),
                 None if prof.get("verified") is None else int(bool(prof["verified"])),
                 prof.get("profile_url"),
                 json.dumps(prof.get("extra") or {}, ensure_ascii=False)))
            out["account_saved"] = True

        conn.commit()
    finally:
        conn.close()
    return out


# ---------------- 读 ----------------

def stats() -> Dict[str, Any]:
    conn = _connect()
    try:
        docs = {r["platform"]: r["c"] for r in conn.execute(
            "SELECT platform, COUNT(*) c FROM documents GROUP BY platform")}
        cmts = {r["platform"]: r["c"] for r in conn.execute(
            "SELECT platform, COUNT(*) c FROM comments GROUP BY platform")}
        accs = {r["platform"]: r["c"] for r in conn.execute(
            "SELECT platform, COUNT(*) c FROM accounts GROUP BY platform")}
    finally:
        conn.close()
    plats = sorted(set(docs) | set(cmts) | set(accs))
    return {
        "documents": sum(docs.values()),
        "comments": sum(cmts.values()),
        "accounts": sum(accs.values()),
        "db_path": db_path(),
        "platforms": [{"platform": p, "documents": docs.get(p, 0),
                       "comments": cmts.get(p, 0), "accounts": accs.get(p, 0)}
                      for p in plats],
    }


def list_documents(*, platform: Optional[str] = None, keyword: Optional[str] = None,
                   limit: int = 20, offset: int = 0) -> Dict[str, Any]:
    where, args = [], []
    if platform:
        where.append("platform = ?")
        args.append(platform)
    if keyword:
        where.append("(title LIKE ? OR content LIKE ?)")
        args += [f"%{keyword}%", f"%{keyword}%"]
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""

    conn = _connect()
    try:
        total = conn.execute(
            f"SELECT COUNT(*) c FROM documents {sql_where}", args).fetchone()["c"]
        rows = [dict(r) for r in conn.execute(
            f"SELECT id, platform, item_key, url, title, author_name, published_at, "
            f"word_count, stats_json, created_at FROM documents {sql_where} "
            f"ORDER BY id DESC LIMIT ? OFFSET ?", (*args, limit, offset))]
        ids = [r["id"] for r in rows]
        counts = {}
        if ids:
            q = ",".join("?" * len(ids))
            counts = {r["doc_id"]: r["c"] for r in conn.execute(
                f"SELECT doc_id, COUNT(*) c FROM comments WHERE doc_id IN ({q}) "
                f"GROUP BY doc_id", ids)}
    finally:
        conn.close()
    for r in rows:
        r["stats"] = json.loads(r.pop("stats_json") or "{}")
        r["comment_count"] = counts.get(r["id"], 0)
    return {"total": total, "limit": limit, "offset": offset, "items": rows}


def get_document(doc_id: int) -> Optional[Dict[str, Any]]:
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
        if not row:
            return None
        item = dict(row)
        cmts = [dict(r) for r in conn.execute(
            "SELECT comment_id, parent_id, author_name, content, like_count, "
            "published_at FROM comments WHERE doc_id = ? "
            "ORDER BY like_count DESC, id", (doc_id,))]
    finally:
        conn.close()
    item["stats"] = json.loads(item.pop("stats_json") or "{}")
    item["comments"] = _tree(cmts)
    return item


def _tree(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """两层评论树：顶级评论各自挂子回复。"""
    by_id = {str(r["comment_id"]): dict(r, children=[]) for r in rows}
    roots = []
    for r in rows:
        node = by_id[str(r["comment_id"])]
        parent = r.get("parent_id")
        if parent and str(parent) in by_id:
            by_id[str(parent)]["children"].append(node)
        else:
            roots.append(node)
    return roots


def list_accounts(platform: Optional[str] = None) -> List[Dict[str, Any]]:
    conn = _connect()
    try:
        if platform:
            rows = conn.execute(
                "SELECT * FROM accounts WHERE platform = ? "
                "ORDER BY last_synced_at DESC", (platform,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM accounts ORDER BY platform, account_id").fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["extra"] = json.loads(d.pop("extra_json") or "{}")
        out.append(d)
    return out
