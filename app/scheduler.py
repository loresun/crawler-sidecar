"""独立模式的定时采集 —— 规则存库，界面里增删改。

跟 8305 那套的区别：8305 的采集组写在 JSON 配置文件里（改完重启生效），
因为那是自用、有终端在手。这个是要分发出去的，对方未必愿意去改文件，
所以规则存在 ``crawler_schedules`` 表里，全部在界面上完成，改完立即生效。

只有独立模式才起调度器：边车模式下数据在 8305，调度也归它管。
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, List, Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app import db
from app.config import get_settings

log = logging.getLogger("crawler_sidecar.scheduler")

_JOB_PREFIX = "sched_"
_scheduler: Optional[AsyncIOScheduler] = None

# 组内每次采集之间的间歇，别把几个平台同时打满
INTER_TASK_SLEEP = 2.0


def parse_cron(expr: str) -> CronTrigger:
    """标准 5 段 cron -> CronTrigger。非法表达式抛 ValueError（带人话）。"""
    parts = (expr or "").split()
    if len(parts) != 5:
        raise ValueError(f"cron 需要 5 段（分 时 日 月 周），收到 {len(parts)} 段：{expr!r}")
    try:
        return CronTrigger(minute=parts[0], hour=parts[1], day=parts[2],
                           month=parts[3], day_of_week=parts[4])
    except ValueError as exc:
        raise ValueError(f"非法 cron 表达式 {expr!r}：{exc}") from exc


# ---------------- CRUD ----------------

def _row_to_dict(r: Dict[str, Any]) -> Dict[str, Any]:
    d = dict(r)
    for k in ("platforms", "targets"):
        v = d.get(k)
        d[k] = v if isinstance(v, list) else json.loads(v or "[]")
    d["enabled"] = bool(d.get("enabled"))
    d["with_comments"] = bool(d.get("with_comments"))
    d["limit"] = d.pop("limit_n", 20)     # limit 是 SQL 关键字，库里存 limit_n
    return d


def list_schedules() -> List[Dict[str, Any]]:
    conn = db.connect()
    try:
        return [_row_to_dict(r) for r in conn.execute(
            "SELECT * FROM crawler_schedules ORDER BY id").fetchall()]
    finally:
        conn.close()


def get_schedule(sid: int) -> Optional[Dict[str, Any]]:
    conn = db.connect()
    try:
        row = conn.execute(
            "SELECT * FROM crawler_schedules WHERE id = ?", (sid,)).fetchone()
    finally:
        conn.close()
    return _row_to_dict(row) if row else None


def _validate(data: Dict[str, Any]) -> None:
    if not (data.get("name") or "").strip():
        raise ValueError("名称不能为空")
    parse_cron(data.get("cron") or "")          # 非法直接抛
    if data.get("mode") not in ("search", "creator"):
        raise ValueError("mode 只能是 search 或 creator")
    if not data.get("platforms"):
        raise ValueError("至少选一个平台")
    if not [t for t in (data.get("targets") or []) if str(t).strip()]:
        raise ValueError("关键词/账号 不能为空")


def create_schedule(data: Dict[str, Any]) -> Dict[str, Any]:
    _validate(data)
    conn = db.connect()
    try:
        cur = conn.execute(
            "INSERT INTO crawler_schedules (name, enabled, cron, mode, platforms, "
            "targets, limit_n, with_comments, comment_limit) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (data["name"].strip(), int(bool(data.get("enabled", True))),
             data["cron"].strip(), data["mode"],
             json.dumps(data["platforms"], ensure_ascii=False),
             json.dumps([str(t).strip() for t in data["targets"] if str(t).strip()],
                        ensure_ascii=False),
             int(data.get("limit") or 20), int(bool(data.get("with_comments", True))),
             int(data.get("comment_limit") or 20)))
        sid = cur.lastrowid
        conn.commit()
    finally:
        conn.close()
    reload_jobs()
    return get_schedule(sid)


def update_schedule(sid: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    if not get_schedule(sid):
        return None
    _validate(data)
    conn = db.connect()
    try:
        conn.execute(
            "UPDATE crawler_schedules SET name=?, enabled=?, cron=?, mode=?, "
            "platforms=?, targets=?, limit_n=?, with_comments=?, comment_limit=? "
            "WHERE id=?",
            (data["name"].strip(), int(bool(data.get("enabled", True))),
             data["cron"].strip(), data["mode"],
             json.dumps(data["platforms"], ensure_ascii=False),
             json.dumps([str(t).strip() for t in data["targets"] if str(t).strip()],
                        ensure_ascii=False),
             int(data.get("limit") or 20), int(bool(data.get("with_comments", True))),
             int(data.get("comment_limit") or 20), sid))
        conn.commit()
    finally:
        conn.close()
    reload_jobs()
    return get_schedule(sid)


def delete_schedule(sid: int) -> bool:
    if not get_schedule(sid):
        return False
    conn = db.connect()
    try:
        conn.execute("DELETE FROM crawler_schedules WHERE id = ?", (sid,))
        conn.commit()
    finally:
        conn.close()
    reload_jobs()
    return True


def _mark_run(sid: int, status: str, saved: int) -> None:
    conn = db.connect()
    try:
        conn.execute(
            f"UPDATE crawler_schedules SET last_run_at={db.now_sql()}, "
            f"last_status=?, last_saved=? WHERE id=?", (status[:250], saved, sid))
        conn.commit()
    finally:
        conn.close()


# ---------------- 执行 ----------------

async def run_schedule(sid: int) -> Dict[str, Any]:
    """跑一条规则：平台 × 目标 逐个采，一个失败不影响其余。"""
    s = get_schedule(sid)
    if not s:
        raise ValueError(f"未找到规则 {sid}")

    from app.browser import get_page
    from app.platforms import REGISTRY
    from app import store

    out = {"id": sid, "name": s["name"], "ok": 0, "failed": 0, "saved": 0,
           "details": []}
    for platform in s["platforms"]:
        impl = REGISTRY.get(platform)
        if impl is None:
            out["failed"] += 1
            out["details"].append({"platform": platform, "error": "未知平台"})
            continue
        for target in s["targets"]:
            try:
                async with get_page() as page:
                    if s["mode"] == "search":
                        res = await impl.search(page, target, s["limit"], 1,
                                                s["with_comments"], s["comment_limit"])
                        kw = target
                    else:
                        res = await impl.creator(page, target, s["limit"],
                                                 s["with_comments"], s["comment_limit"])
                        kw = None
                saved = await asyncio.to_thread(store.save_result, res.model_dump(), keyword=kw)
                out["ok"] += 1
                out["saved"] += saved["saved"]
                out["details"].append({"platform": platform, "target": target,
                                       "saved": saved["saved"],
                                       "comments": saved["comments_saved"]})
            except Exception as exc:  # noqa: BLE001
                out["failed"] += 1
                out["details"].append({"platform": platform, "target": target,
                                       "error": str(exc)[:200]})
                log.warning("[sched] 规则 %s 的 %s/%s 失败: %s",
                            s["name"], platform, target, exc)
            await asyncio.sleep(INTER_TASK_SLEEP)

    status = f"成功 {out['ok']} / 失败 {out['failed']}"
    await asyncio.to_thread(_mark_run, sid, status, out["saved"])
    log.info("[sched] 规则 %s 完成：%s，新增 %d", s["name"], status, out["saved"])
    return out


# ---------------- 调度器 ----------------

def get_scheduler() -> AsyncIOScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = AsyncIOScheduler()
    return _scheduler


def start() -> int:
    """独立模式才起。返回注册的任务数。"""
    if not get_settings().standalone:
        log.info("[sched] 边车模式，不起调度器（调度归 8305）")
        return 0
    sc = get_scheduler()
    if not sc.running:
        sc.start()
    return reload_jobs()


def reload_jobs() -> int:
    """按库里的规则重建任务。改完规则立即生效，不用重启。"""
    sc = get_scheduler()
    if not sc.running:
        return 0
    for job in list(sc.get_jobs()):
        if job.id.startswith(_JOB_PREFIX):
            sc.remove_job(job.id)
    n = 0
    for s in list_schedules():
        if not s["enabled"]:
            continue
        try:
            trigger = parse_cron(s["cron"])
        except ValueError as exc:
            log.warning("[sched] 跳过规则 %s：%s", s["name"], exc)
            continue
        sc.add_job(run_schedule, trigger=trigger, args=[s["id"]],
                   id=f"{_JOB_PREFIX}{s['id']}", replace_existing=True,
                   misfire_grace_time=3600, coalesce=True, max_instances=1)
        n += 1
    log.info("[sched] 已注册 %d 条定时规则", n)
    return n


def jobs_info() -> List[Dict[str, Any]]:
    sc = get_scheduler()
    out = []
    for j in sc.get_jobs():
        if not j.id.startswith(_JOB_PREFIX):
            continue
        nxt = getattr(j, "next_run_time", None)
        out.append({"id": j.id, "schedule_id": int(j.id[len(_JOB_PREFIX):]),
                    "next_run": str(nxt) if nxt else None})
    return out
