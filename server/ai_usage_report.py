"""按账号推送 AI 采用率：定时汇总昨日，手动汇总最近 24 小时。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
import re
import threading
import time
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .assets_api import load_feishu_bot
from .db import Database
from .feishu import FeishuError
from .runtime_paths import active_work

logger = logging.getLogger("qimu.ai_usage_report")
router = APIRouter(prefix="/api")
BEIJING = timezone(timedelta(hours=8))
DEFAULTS = {
    "settingAi": False,
    "settingAiUsageReport": False,
    "aiUsageReportTime": "09:00",
    "aiUsageReportBot": 0,
    "aiUsageReportChat": "",
    "aiUsageReportChatName": "",
    "aiUsageReportAccounts": [],
}
MAX_ATTEMPTS = 3
RETRY_DELAYS = (30, 60)
# 飞书 UUID 的幂等时间为一小时，给请求耗时和时钟误差留出余量。
SAFE_RETRY_SECONDS = 50 * 60
SENDING_TIMEOUT_SECONDS = 60
POLL_SECONDS = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_usage_report_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    workspace_name TEXT NOT NULL,
    account_id INTEGER NOT NULL DEFAULT 0,
    account_name TEXT NOT NULL DEFAULT '',
    report_kind TEXT NOT NULL DEFAULT 'daily',
    range_start REAL NOT NULL DEFAULT 0,
    range_end REAL NOT NULL DEFAULT 0,
    report_date TEXT NOT NULL,
    report_time TEXT NOT NULL DEFAULT '09:00',
    bot_asset_id INTEGER NOT NULL DEFAULT 0,
    bot_app_id TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT '',
    chat_name TEXT NOT NULL DEFAULT '',
    stats_json TEXT NOT NULL,
    card_json TEXT NOT NULL,
    request_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    first_attempt_at REAL,
    error TEXT NOT NULL DEFAULT '',
    message_id TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(request_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ai_usage_report_daily
    ON ai_usage_report_outbox(workspace_id,account_id,report_date) WHERE report_kind='daily';
CREATE INDEX IF NOT EXISTS idx_ai_usage_report_ready
    ON ai_usage_report_outbox(status,next_attempt_at,id);
CREATE TABLE IF NOT EXISTS ai_usage_report_schedule (
    workspace_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    config_key TEXT NOT NULL,
    scheduled_since REAL NOT NULL,
    next_due_at REAL NOT NULL,
    PRIMARY KEY(workspace_id,account_id)
);
"""

_work_lock = threading.RLock()
_start_lock = threading.Lock()
_thread = None


class PushAccountReport(BaseModel):
    accountId: int = Field(gt=0)
    requestId: uuid.UUID


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _reply_counts(connection, workspace_id, range_start, range_end, account_id) -> dict:
    """按 Excel 使用记录的粒度计数：有实际外发的一条建议记录最多一票。"""
    counts = {"direct": 0, "modified": 0, "unused": 0, "not_generated": 0}
    sql = (
        "SELECT r.record_id,r.status,b.send_time,m.raw_json "
        "FROM ai_reply_records r JOIN ai_reply_outbound b ON b.record_id=r.record_id AND b.cid=r.cid "
        "LEFT JOIN messages m ON m.id=b.message_row_id AND m.conversation_id=b.cid AND m.account_id=r.account_id "
        "JOIN workspace_accounts wa ON wa.account_id=CAST(r.account_id AS INTEGER) "
        "WHERE wa.workspace_id=? AND b.send_time>=? AND b.send_time<? "
        "AND (LENGTH(TRIM(r.actual_text))>0 OR r.actual_images!='[]')")
    params = [workspace_id, range_start, range_end]
    if account_id is not None:
        sql += " AND r.account_id=?"
        params.append(str(account_id))
    sql += " ORDER BY b.send_time,b.id"
    seen = set()
    for row in connection.execute(sql, tuple(params)):
        record_id = row["record_id"]
        if record_id in seen:
            continue
        raw = json.loads(row["raw_json"] or "{}")
        if any(raw.get(key) for key in ("table_record", "join_guide", "new_friend")):
            continue
        status = row["status"]
        if status not in counts:
            continue
        seen.add(record_id)
        counts[status] += 1
    return counts


def collect_range_stats(connection_or_db, workspace_id, range_start, range_end, *, account_id=None) -> dict:
    """以实际回复证据取样，兼容 Excel 已保存的历史记录和发送操作。"""
    if hasattr(connection_or_db, "connection"):
        with connection_or_db.connection() as connection:
            return collect_range_stats(connection, workspace_id, range_start, range_end, account_id=account_id)
    counts = _reply_counts(connection_or_db, workspace_id, range_start, range_end, account_id)
    total = sum(counts.values())
    ratios = {f"{key}_ratio": "—" for key in counts}
    if total:
        # 最大余数分配 1000 个千分点，四类显示比例合计为 100.0%。
        units = {key: value * 1000 // total for key, value in counts.items()}
        order = sorted(counts, key=lambda key: counts[key] * 1000 % total, reverse=True)
        for key in order[:1000 - sum(units.values())]:
            units[key] += 1
        ratios = {f"{key}_ratio": f"{value // 10}.{value % 10}%" for key, value in units.items()}
    return {
        "workspace_id": int(workspace_id), "account_id": account_id,
        "range_start": range_start, "range_end": range_end,
        "total": total, **counts, **ratios,
        "note": "" if total else "该时段无符合统计口径的人工回复",
    }


def collect_stats(connection_or_db, workspace_id, report_date, *, account_id=None) -> dict:
    """定时日报按北京时间自然日汇总。"""
    if isinstance(report_date, datetime):
        report_date = report_date.date()
    day = date.fromisoformat(report_date) if isinstance(report_date, str) else report_date
    start = datetime.combine(day, datetime.min.time(), tzinfo=BEIJING)
    stats = collect_range_stats(connection_or_db, workspace_id, int(start.timestamp()),
                                int((start + timedelta(days=1)).timestamp()), account_id=account_id)
    return {**stats, "report_date": day.isoformat()}


def _config(connection, settings_json) -> dict:
    settings = {**DEFAULTS, **json.loads(settings_json or "{}")}
    bot_id = int(settings.get("aiUsageReportBot") or 0)
    asset = connection.execute(
        "SELECT config FROM assets WHERE id=? AND kind='feishu'", (bot_id,)).fetchone() if bot_id else None
    app_id = str(json.loads(asset["config"] or "{}").get("appId") or "").strip() if asset else ""
    return {
        "ai_enabled": bool(settings["settingAi"]),
        "enabled": bool(settings["settingAi"] and settings["settingAiUsageReport"]),
        "time": str(settings["aiUsageReportTime"]),
        "bot_asset_id": bot_id, "bot_app_id": app_id,
        "chat_id": str(settings.get("aiUsageReportChat") or "").strip(),
        "chat_name": str(settings.get("aiUsageReportChatName") or "").strip(),
        "account_ids": [int(value) for value in settings.get("aiUsageReportAccounts") or []],
    }


def _yesterday(now) -> str:
    return (datetime.fromtimestamp(now, BEIJING).date() - timedelta(days=1)).isoformat()


def _account(connection, workspace_id, account_id):
    return connection.execute(
        "SELECT a.id,a.username,a.corp_name,a.user_id FROM accounts a "
        "JOIN workspace_accounts wa ON wa.account_id=a.id WHERE wa.workspace_id=? AND a.id=?",
        (workspace_id, account_id)).fetchone()


def _account_name(account) -> str:
    return account["username"] or account["corp_name"] or account["user_id"] or f"账号 {account['id']}"


def _card(workspace_name, account_name, stats, report_kind) -> dict:
    start = datetime.fromtimestamp(stats["range_start"], BEIJING).strftime("%Y-%m-%d %H:%M")
    end = datetime.fromtimestamp(stats["range_end"], BEIJING).strftime("%Y-%m-%d %H:%M")
    lines = [f"分组：{workspace_name}", f"企微账号：{account_name}",
             f"统计时段：{start} 至 {end}（北京时间）",
             f"有效人工回复：{stats['total']}", "",
             f"直接采用：{stats['direct']}（{stats['direct_ratio']}）",
             f"修改：{stats['modified']}（{stats['modified_ratio']}）",
             f"未采用：{stats['unused']}（{stats['unused_ratio']}）",
             f"未生成：{stats['not_generated']}（{stats['not_generated_ratio']}）"]
    if stats["note"]:
        lines.extend(["", stats["note"]])
    title = "AI 建议回复每日采用率" if report_kind == "daily" else "AI 建议回复采用率（最近24小时）"
    return {
        "schema": "2.0", "config": {"width_mode": "default", "enable_forward": False},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
        "body": {"elements": [{"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}}]},
    }


def _enqueue(connection, workspace, account, config, stats, report_kind, request_id, now) -> int:
    name = _account_name(account)
    connection.execute(
        "INSERT INTO ai_usage_report_outbox(workspace_id,workspace_name,account_id,account_name,report_kind,"
        "range_start,range_end,report_date,report_time,bot_asset_id,bot_app_id,chat_id,chat_name,stats_json,"
        "card_json,request_id,next_attempt_at,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT DO NOTHING",
        (workspace["id"], workspace["name"], account["id"], name, report_kind,
         stats["range_start"], stats["range_end"], stats["report_date"], config["time"], config["bot_asset_id"],
         config["bot_app_id"], config["chat_id"], config["chat_name"], _json(stats),
         _json(_card(workspace["name"], name, stats, report_kind)), request_id, now, now, now))
    return connection.execute("SELECT id FROM ai_usage_report_outbox WHERE request_id=?", (request_id,)).fetchone()["id"]


def _next_due(now, report_time) -> float:
    local = datetime.fromtimestamp(now, BEIJING)
    hour, minute = map(int, report_time.split(":"))
    due = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if due <= local:
        due += timedelta(days=1)
    return due.timestamp()


def _sync_workspace_schedule(connection, workspace, now):
    config = _config(connection, workspace["settings"])
    enabled = (config["enabled"] and config["bot_asset_id"] and config["bot_app_id"] and config["chat_id"]
               and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", config["time"]))
    accounts = []
    if enabled:
        for account_id in dict.fromkeys(config["account_ids"]):
            account = _account(connection, workspace["id"], account_id)
            if account is not None:
                accounts.append(account)
    selected = {account["id"] for account in accounts}
    for row in connection.execute(
            "SELECT account_id FROM ai_usage_report_schedule WHERE workspace_id=?", (workspace["id"],)).fetchall():
        if row["account_id"] not in selected:
            connection.execute("DELETE FROM ai_usage_report_schedule WHERE workspace_id=? AND account_id=?",
                               (workspace["id"], row["account_id"]))
    for account in accounts:
        key = _json([config["time"], config["bot_asset_id"], config["bot_app_id"],
                     config["chat_id"], account["user_id"]])
        saved = connection.execute(
            "SELECT config_key FROM ai_usage_report_schedule WHERE workspace_id=? AND account_id=?",
            (workspace["id"], account["id"])).fetchone()
        if saved and saved["config_key"] == key:
            continue
        # 首次启用、新勾选或更换配置只预约未来时点，不补发已经过去的日报。
        connection.execute(
            "INSERT INTO ai_usage_report_schedule(workspace_id,account_id,config_key,scheduled_since,next_due_at) "
            "VALUES (?,?,?,?,?) ON CONFLICT(workspace_id,account_id) DO UPDATE SET "
            "config_key=excluded.config_key,scheduled_since=excluded.scheduled_since,next_due_at=excluded.next_due_at",
            (workspace["id"], account["id"], key, now, _next_due(now, config["time"])))
    return config, accounts


def sync_schedule(db: Database, workspace_id: int) -> None:
    """保存设置时建立日程；无关设置的保存不改变已预约时点。"""
    with db.transaction() as connection:
        workspace = connection.execute("SELECT id,name,settings FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
        if workspace:
            _sync_workspace_schedule(connection, workspace, time.time())
        else:
            connection.execute("DELETE FROM ai_usage_report_schedule WHERE workspace_id=?", (workspace_id,))


def _enqueue_today(connection, now) -> None:
    local = datetime.fromtimestamp(now, BEIJING)
    report_date = _yesterday(now)
    for workspace in connection.execute("SELECT id,name,settings FROM workspaces ORDER BY id").fetchall():
        config, accounts = _sync_workspace_schedule(connection, workspace, now)
        for account in accounts:
            schedule = connection.execute(
                "SELECT next_due_at FROM ai_usage_report_schedule WHERE workspace_id=? AND account_id=?",
                (workspace["id"], account["id"])).fetchone()
            if schedule["next_due_at"] > now:
                continue
            due_date = datetime.fromtimestamp(schedule["next_due_at"], BEIJING).date()
            existing = connection.execute(
                "SELECT 1 FROM ai_usage_report_outbox WHERE workspace_id=? AND account_id=? "
                "AND report_date=? AND report_kind='daily'",
                (workspace["id"], account["id"], report_date)).fetchone()
            if due_date == local.date() and not existing:
                stats = collect_stats(connection, workspace["id"], report_date, account_id=account["id"])
                _enqueue(connection, workspace, account, config, stats, "daily", str(uuid.uuid4()), now)
            connection.execute(
                "UPDATE ai_usage_report_schedule SET next_due_at=? WHERE workspace_id=? AND account_id=?",
                (_next_due(now, config["time"]), workspace["id"], account["id"]))


def _cancel_reason(connection, row, now) -> str:
    workspace = connection.execute("SELECT settings FROM workspaces WHERE id=?", (row["workspace_id"],)).fetchone()
    if not workspace:
        return "分组已删除，取消待发统计"
    if not row["account_id"] or row["report_kind"] == "legacy":
        return "已改为按账号推送，取消旧分组合计日报"
    config = _config(connection, workspace["settings"])
    if not config["ai_enabled"]:
        return "AI 建议回复已关闭，取消待发统计"
    if _account(connection, row["workspace_id"], row["account_id"]) is None:
        return "账号已移出分组，取消待发统计"
    if config["bot_asset_id"] != row["bot_asset_id"] or config["chat_id"] != row["chat_id"]:
        return "机器人或通知群已更改，取消旧统计"
    if config["bot_app_id"] != row["bot_app_id"]:
        return "机器人应用身份已更改，取消旧统计"
    if row["report_kind"] == "daily":
        schedule = connection.execute(
            "SELECT scheduled_since FROM ai_usage_report_schedule WHERE workspace_id=? AND account_id=?",
            (row["workspace_id"], row["account_id"])).fetchone()
        if not schedule or row["created_at"] < schedule["scheduled_since"]:
            return "定时日报从下一个预约时点生效，取消旧补发任务"
        if not config["enabled"]:
            return "每日采用率通知已关闭，取消待发日报"
        if row["account_id"] not in config["account_ids"]:
            return "账号已取消定时推送，取消待发日报"
        if config["time"] != row["report_time"]:
            return "每日时间已更改，取消旧日报"
        if row["report_date"] != _yesterday(now):
            return "已超出昨日调度范围，不补发历史日报"
    return ""


def _outside_retry_window(row, now) -> bool:
    return row["attempts"] > 0 and (row["first_attempt_at"] is None
                                   or now - row["first_attempt_at"] >= SAFE_RETRY_SECONDS)


def _review_error(row) -> str:
    return ((row["error"] + "；" if row["error"] else "")
            + "发送结果未确认或已用尽重试次数，已停止自动重试，请人工核对飞书消息")


def _recover(connection, now) -> None:
    for row in connection.execute(
            "SELECT * FROM ai_usage_report_outbox WHERE status IN ('pending','sending')").fetchall():
        if row["status"] == "sending" and now - row["updated_at"] < SENDING_TIMEOUT_SECONDS:
            continue
        reason = _cancel_reason(connection, row, now)
        if reason or _outside_retry_window(row, now) or row["attempts"] >= MAX_ATTEMPTS:
            connection.execute(
                "UPDATE ai_usage_report_outbox SET status=?,error=?,updated_at=? WHERE id=?",
                ("cancelled" if reason else "needs_review", reason or _review_error(row), now, row["id"]))
        elif row["status"] == "sending":
            connection.execute(
                "UPDATE ai_usage_report_outbox SET status='pending',next_attempt_at=?,updated_at=? WHERE id=?",
                (max(now, row["updated_at"] + RETRY_DELAYS[min(max(row["attempts"] - 1, 0), 1)]), now, row["id"]))


def _deliver(db, secrets, notification_id, clock) -> int:
    # 每张卡片从领取到发送结果共用活动门禁，HTTP 在数据库事务之外。
    with active_work() as admitted:
        if not admitted:
            return 0
        with _work_lock:
            now = clock()
            with db.transaction() as connection:
                row = connection.execute(
                    "SELECT * FROM ai_usage_report_outbox WHERE id=? AND status='pending' AND next_attempt_at<=?",
                    (notification_id, now)).fetchone()
                if not row:
                    return 0
                reason = _cancel_reason(connection, row, now)
                if reason or _outside_retry_window(row, now) or row["attempts"] >= MAX_ATTEMPTS:
                    connection.execute(
                        "UPDATE ai_usage_report_outbox SET status=?,error=?,updated_at=? WHERE id=?",
                        ("cancelled" if reason else "needs_review", reason or _review_error(row), now, row["id"]))
                    return 0
                attempts = row["attempts"] + 1
                first_attempt_at = row["first_attempt_at"] if row["first_attempt_at"] is not None else now
                claimed = connection.execute(
                    "UPDATE ai_usage_report_outbox SET status='sending',attempts=?,"
                    "first_attempt_at=COALESCE(first_attempt_at,?),updated_at=? WHERE id=? AND status='pending'",
                    (attempts, first_attempt_at, now, row["id"])).rowcount
                if not claimed:
                    return 0
            try:
                bot = load_feishu_bot(db, secrets, row["bot_asset_id"])
                with db.transaction() as connection:
                    current = connection.execute(
                        "SELECT * FROM ai_usage_report_outbox WHERE id=? AND status='sending' AND attempts=?",
                        (row["id"], attempts)).fetchone()
                    if not current:
                        return 0
                    now = clock()
                    reason = _cancel_reason(connection, row, now)
                    if bot.app_id != row["bot_app_id"]:
                        reason = "机器人应用身份已更改，取消旧统计"
                    expired = now - first_attempt_at >= SAFE_RETRY_SECONDS
                    if reason or expired:
                        connection.execute(
                            "UPDATE ai_usage_report_outbox SET status=?,error=?,updated_at=? WHERE id=?",
                            ("cancelled" if reason else "needs_review", reason or _review_error(current), now, row["id"]))
                        return 0
                message_id = bot.send_card(row["chat_id"], json.loads(row["card_json"]), uuid=row["request_id"])
                if not message_id:
                    raise FeishuError("飞书没有返回消息 ID")
            except Exception as exc:
                now = clock()
                error = str(exc)[:500] or type(exc).__name__
                with db.transaction() as connection:
                    current = connection.execute(
                        "SELECT * FROM ai_usage_report_outbox WHERE id=? AND status='sending' AND attempts=?",
                        (row["id"], attempts)).fetchone()
                    if not current:
                        return 0
                    reason = _cancel_reason(connection, row, now)
                    expired = now - first_attempt_at >= SAFE_RETRY_SECONDS
                    status = "cancelled" if reason else "needs_review" if expired or attempts >= MAX_ATTEMPTS else "pending"
                    if status == "needs_review":
                        error += "；已停止自动重试，请人工核对飞书消息"
                    connection.execute(
                        "UPDATE ai_usage_report_outbox SET status=?,next_attempt_at=?,error=?,updated_at=? "
                        "WHERE id=? AND status='sending' AND attempts=?",
                        (status, now + RETRY_DELAYS[min(attempts - 1, 1)], reason or error, now, row["id"], attempts))
                logger.warning("AI 采用率推送失败 id=%s: %s", row["id"], reason or error)
                return 0
            with db.transaction() as connection:
                saved = connection.execute(
                    "UPDATE ai_usage_report_outbox SET status='sent',message_id=?,error='',updated_at=? "
                    "WHERE id=? AND status='sending' AND attempts=?",
                    (message_id, clock(), row["id"], attempts)).rowcount
            if saved:
                logger.info("AI 采用率已推送 workspace=%s account=%s kind=%s id=%s",
                            row["workspace_id"], row["account_id"], row["report_kind"], row["id"])
            return int(bool(saved))


def _manual_result(db, notification_id) -> dict:
    row = db.query_one("SELECT * FROM ai_usage_report_outbox WHERE id=?", (notification_id,))
    details = {
        "sent": "已推送该账号昨天同一时间至现在的统计结果",
        "pending": "已登记推送，发送未确认时会使用同一请求重试，请勿重复提交",
        "sending": "正在推送，请稍后查看通知群",
        "needs_review": "推送结果待核对，请先查看通知群，系统已停止自动重试",
        "failed": "推送失败，请查看通知群及错误信息",
        "cancelled": "本次推送已取消，请核对保存的机器人、通知群和账号归属",
    }
    return {"ok": True, "notificationId": row["id"], "status": row["status"],
            "detail": details.get(row["status"], "已登记推送"),
            "rangeStart": row["range_start"], "rangeEnd": row["range_end"]}


@router.post("/workspaces/{workspace_id}/ai-usage-report/push")
def push_account_report(workspace_id: int, body: PushAccountReport, request: Request):
    """明确点击时按保存的通知目标推送，不改变定时开关和勾选账号。"""
    db = request.app.state.db
    request_id = str(body.requestId)
    with active_work() as admitted:
        if not admitted:
            raise HTTPException(503, "当前版本待机，请通过网关使用生效版本")
        with _work_lock:
            with db.transaction() as connection:
                workspace = connection.execute("SELECT id,name,settings FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
                if workspace is None:
                    raise HTTPException(404, "分组不存在")
                account = _account(connection, workspace_id, body.accountId)
                if account is None:
                    raise HTTPException(404, "账号不属于当前分组")
                config = _config(connection, workspace["settings"])
                if not config["ai_enabled"]:
                    raise HTTPException(400, "请先开启 AI 建议回复并保存设置，再推送统计")
                existing = connection.execute(
                    "SELECT id,workspace_id,account_id,report_kind FROM ai_usage_report_outbox WHERE request_id=?",
                    (request_id,)).fetchone()
                if existing:
                    if (existing["workspace_id"] != workspace_id or existing["account_id"] != body.accountId
                            or existing["report_kind"] != "manual"):
                        raise HTTPException(409, "本次推送标识已经用于另一账号或报告")
                    notification_id = existing["id"]
                else:
                    if not config["bot_asset_id"] or not config["bot_app_id"] or not config["chat_id"].startswith("oc_"):
                        raise HTTPException(400, "请先在采用率日报中选择有效机器人和通知群并保存设置")
                    now = time.time()
                    end = datetime.fromtimestamp(now, BEIJING)
                    start = end - timedelta(days=1)
                    stats = collect_range_stats(connection, workspace_id, start.timestamp(), end.timestamp(),
                                                account_id=body.accountId)
                    stats["report_date"] = end.date().isoformat()
                    notification_id = _enqueue(connection, workspace, account, config, stats, "manual", request_id, now)
        _deliver(db, request.app.state.secrets, notification_id, time.time)
    return _manual_result(db, notification_id)


def process_once(db: Database, secrets, *, clock=None, limit=10) -> int:
    """每个勾选账号一天一份日报，手动任务与定时任务共用发送队列。"""
    clock = clock or time.time
    with active_work() as admitted:
        if not admitted:
            return 0
        with _work_lock:
            now = clock()
            with db.transaction() as connection:
                _recover(connection, now)
                _enqueue_today(connection, now)
                rows = connection.execute(
                    "SELECT id FROM ai_usage_report_outbox WHERE status='pending' AND next_attempt_at<=? "
                    "ORDER BY id LIMIT ?", (now, max(0, int(limit)))).fetchall()
    return sum(_deliver(db, secrets, row["id"], clock) for row in rows)


def recover(db: Database) -> None:
    with active_work() as admitted:
        if not admitted:
            return
        with _work_lock:
            with db.transaction() as connection:
                _recover(connection, time.time())


def on_start(db: Database, secrets) -> None:
    global _thread
    with _start_lock:
        if _thread is not None and _thread.is_alive():
            return

        def run():
            pause = threading.Event()
            while True:
                try:
                    process_once(db, secrets)
                except Exception:
                    logger.exception("AI 采用率后台处理失败")
                pause.wait(POLL_SECONDS)

        _thread = threading.Thread(target=run, daemon=True, name="ai-usage-report")
        _thread.start()
