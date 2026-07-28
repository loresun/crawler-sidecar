"""独立模式的存储 —— 让 sidecar 能独立成一个完整产品。

设计意图：这个项目要能整体分发出去。别人拿到它，配一个库（SQLite 或 MySQL），
就有「采集 + 存储 + 界面」的闭环，不需要 8305。

所以这里**刻意不复用 8305 的任何代码**（那边是双方言 + 事件总线 + 向量化）。
这份重复是可分发性的代价，是有意的。

两种落库后端由 ``app/db.py`` 抹平（``CRAWLER_DB_BACKEND=sqlite|mysql``）：
SQL 一律用 ``?`` 占位符和 SQLite 方言写，只有 DDL 与 upsert 子句按方言取。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from app import db
from app.config import get_settings

log = logging.getLogger("crawler_sidecar.store")

reset_cache = db.reset_cache


def db_identity() -> str:
    return get_settings().db_identity()


# ---------------- 写 ----------------

_CMT_COLS = ("platform", "item_key", "doc_id", "comment_id", "parent_id",
             "author_name", "author_id", "content", "like_count", "published_at")

_ACC_COLS = ("platform", "account_id", "nickname", "avatar_url", "description",
             "follower_count", "following_count", "post_count", "verified",
             "profile_url", "extra_json")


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

    conn = db.connect()
    try:
        for it in items:
            url = (it.get("url") or "").strip()
            item_key = str(it.get("item_key") or "")
            if not url:
                out["skipped"] += 1
                continue
            author = it.get("author") or {}
            content = it.get("content") or ""
            row = conn.execute("SELECT id FROM crawler_documents WHERE url = ?", (url,)).fetchone()
            payload = (
                platform, item_key, url, it.get("title") or content[:60] or url,
                content, author.get("name"), author.get("id"),
                it.get("published_at"),
                json.dumps(it.get("stats") or {}, ensure_ascii=False),
                keyword, len(content),
            )
            if row:
                conn.execute(
                    "UPDATE crawler_documents SET platform=?, item_key=?, url=?, title=?, "
                    "content=?, author_name=?, author_id=?, published_at=?, "
                    "stats_json=?, keyword=?, word_count=? WHERE id=?",
                    (*payload, row["id"]))
                doc_id_by_item[item_key] = int(row["id"])
                out["updated"] += 1
            else:
                cur = conn.execute(
                    "INSERT INTO crawler_documents (platform, item_key, url, title, content, "
                    "author_name, author_id, published_at, stats_json, keyword, word_count) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)", payload)
                doc_id_by_item[item_key] = cur.lastrowid
                out["saved"] += 1

        cmt_sql = (
            f"INSERT INTO crawler_comments ({', '.join(_CMT_COLS)}) "
            f"VALUES ({', '.join(['?'] * len(_CMT_COLS))})"
            + db.upsert_suffix("crawler_comments", "platform, comment_id", {
                # 本次没解析出 doc_id 时保留已有的，别抹成 NULL
                "doc_id": "COALESCE(EXCLUDED.doc_id, TABLE.doc_id)",
                "content": "EXCLUDED.content",
                "like_count": "EXCLUDED.like_count",
                "parent_id": "EXCLUDED.parent_id",
            }))
        for c in (result.get("comments") or []):
            item_key = str(c.get("item_key") or "")
            comment_id = str(c.get("comment_id") or "")
            if not item_key or not comment_id:
                continue
            conn.execute(cmt_sql, (
                platform, item_key, doc_id_by_item.get(item_key), comment_id,
                c.get("parent_id"), c.get("author_name"), c.get("author_id"),
                c.get("content") or "", int(c.get("like_count") or 0),
                c.get("published_at")))
            out["comments_saved"] += 1

        prof = result.get("profile")
        if prof and prof.get("account_id"):
            acc_sql = (
                f"INSERT INTO crawler_accounts ({', '.join(_ACC_COLS)}, last_synced_at) "
                f"VALUES ({', '.join(['?'] * len(_ACC_COLS))}, {db.now_sql()})"
                + db.upsert_suffix("crawler_accounts", "platform, account_id", {
                    **{c: f"EXCLUDED.{c}" for c in _ACC_COLS[2:]},
                    "last_synced_at": db.now_sql(),
                }))
            conn.execute(acc_sql, (
                prof.get("platform") or platform, prof.get("account_id"),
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
    conn = db.connect()
    try:
        docs = {r["platform"]: r["c"] for r in conn.execute(
            "SELECT platform, COUNT(*) AS c FROM crawler_documents GROUP BY platform").fetchall()}
        cmts = {r["platform"]: r["c"] for r in conn.execute(
            "SELECT platform, COUNT(*) AS c FROM crawler_comments GROUP BY platform").fetchall()}
        accs = {r["platform"]: r["c"] for r in conn.execute(
            "SELECT platform, COUNT(*) AS c FROM crawler_accounts GROUP BY platform").fetchall()}
    finally:
        conn.close()
    plats = sorted(set(docs) | set(cmts) | set(accs))
    return {
        "documents": sum(docs.values()),
        "comments": sum(cmts.values()),
        "accounts": sum(accs.values()),
        "backend": db.backend(),
        "db": db_identity(),
        "platforms": [{"platform": p, "documents": docs.get(p, 0),
                       "comments": cmts.get(p, 0), "accounts": accs.get(p, 0)}
                      for p in plats],
    }


def list_documents(*, platform: Optional[str] = None, keyword: Optional[str] = None,
                   limit: int = 20, offset: int = 0) -> Dict[str, Any]:
    where: List[str] = []
    args: List[Any] = []
    if platform:
        where.append("platform = ?")
        args.append(platform)
    if keyword:
        where.append("(title LIKE ? OR content LIKE ?)")
        args += [f"%{keyword}%", f"%{keyword}%"]
    sql_where = ("WHERE " + " AND ".join(where)) if where else ""

    conn = db.connect()
    try:
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM crawler_documents {sql_where}", args).fetchone()["c"]
        rows = conn.execute(
            f"SELECT id, platform, item_key, url, title, author_name, published_at, "
            f"word_count, stats_json, created_at FROM crawler_documents {sql_where} "
            f"ORDER BY id DESC LIMIT ? OFFSET ?", (*args, limit, offset)).fetchall()
        ids = [r["id"] for r in rows]
        counts: Dict[Any, int] = {}
        if ids:
            q = ",".join("?" * len(ids))
            counts = {r["doc_id"]: r["c"] for r in conn.execute(
                f"SELECT doc_id, COUNT(*) AS c FROM crawler_comments WHERE doc_id IN ({q}) "
                f"GROUP BY doc_id", ids).fetchall()}
    finally:
        conn.close()
    for r in rows:
        r["stats"] = _loads(r.pop("stats_json"))
        r["comment_count"] = counts.get(r["id"], 0)
    return {"total": total, "limit": limit, "offset": offset, "items": rows}


def _loads(v: Any) -> Dict[str, Any]:
    """MySQL 的 JSON 列可能直接返回 dict，SQLite 返回字符串。"""
    if isinstance(v, dict):
        return v
    if not v:
        return {}
    try:
        return json.loads(v)
    except (json.JSONDecodeError, TypeError):
        return {}


def get_document(doc_id: int) -> Optional[Dict[str, Any]]:
    conn = db.connect()
    try:
        item = conn.execute("SELECT * FROM crawler_documents WHERE id = ?", (doc_id,)).fetchone()
        if not item:
            return None
        cmts = conn.execute(
            "SELECT comment_id, parent_id, author_name, content, like_count, "
            "published_at FROM crawler_comments WHERE doc_id = ? "
            "ORDER BY like_count DESC, id", (doc_id,)).fetchall()
    finally:
        conn.close()
    item["stats"] = _loads(item.pop("stats_json"))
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
    conn = db.connect()
    try:
        if platform:
            rows = conn.execute(
                "SELECT * FROM crawler_accounts WHERE platform = ? "
                "ORDER BY last_synced_at DESC", (platform,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM crawler_accounts ORDER BY platform, account_id").fetchall()
    finally:
        conn.close()
    for r in rows:
        r["extra"] = _loads(r.pop("extra_json"))
    return rows
