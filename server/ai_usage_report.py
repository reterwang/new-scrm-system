"""分组 AI 建议回复每日采用率：北京时间昨日汇总，独立开关和持久 outbox。"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
import re
import threading
import time
import uuid

from .assets_api import load_feishu_bot
from .db import Database
from .feishu import FeishuError
from .runtime_paths import active_work

logger = logging.getLogger("qimu.ai_usage_report")
BEIJING = timezone(timedelta(hours=8))
DEFAULTS = {
    "settingAiUsageReport": False,
    "aiUsageReportTime": "09:00",
    "aiUsageReportBot": 0,
    "aiUsageReportChat": "",
    "aiUsageReportChatName": "",
}
MAX_ATTEMPTS = 3
RETRY_DELAYS = (30, 60)
# 飞书 UUID 的幂等时间为一小时，给请求耗时和时钟误差留出余量。
SAFE_RETRY_SECONDS = 50 * 60
# token 和发卡请求各有 15 秒超时；其他 worker 不接管刚领取的发送。
SENDING_TIMEOUT_SECONDS = 60
POLL_SECONDS = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_usage_report_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    workspace_name TEXT NOT NULL,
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
    UNIQUE(workspace_id,report_date)
);
CREATE INDEX IF NOT EXISTS idx_ai_usage_report_ready
    ON ai_usage_report_outbox(status,next_attempt_at,id);
"""

_work_lock = threading.RLock()
_start_lock = threading.Lock()
_thread = None


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def collect_stats(connection_or_db, workspace_id, report_date) -> dict:
    """只计已有统计资格且完整发送成功的 operation；比例是带 % 的显示文本。"""
    if hasattr(connection_or_db, "connection"):
        with connection_or_db.connection() as connection:
            return collect_stats(connection, workspace_id, report_date)
    if isinstance(report_date, datetime):
        report_date = report_date.date()
    day = date.fromisoformat(report_date) if isinstance(report_date, str) else report_date
    start = datetime.combine(day, datetime.min.time(), tzinfo=BEIJING)
    counts = {"direct": 0, "modified": 0, "unused": 0, "not_generated": 0}
    for row in connection_or_db.execute(
            "SELECT adoption_status,COUNT(*) FROM ai_reply_operations "
            "WHERE workspace_id=? AND finished_at>=? AND finished_at<? "
            "AND ai_record_id!='' AND state='sent' "
            "AND adoption_status IN ('direct','modified','unused','not_generated') GROUP BY adoption_status",
            (workspace_id, int(start.timestamp()), int((start + timedelta(days=1)).timestamp()))):
        counts[row[0]] = int(row[1])
    total = sum(counts.values())
    ratios = {f"{key}_ratio": "—" for key in counts}
    if total:
        # 共同分母下按最大余数分配 1000 个千分点，显示合计恰好 100.0%。
        units = {key: value * 1000 // total for key, value in counts.items()}
        remainder_order = sorted(counts, key=lambda key: counts[key] * 1000 % total, reverse=True)
        for key in remainder_order[:1000 - sum(units.values())]:
            units[key] += 1
        ratios = {f"{key}_ratio": f"{value // 10}.{value % 10}%" for key, value in units.items()}
    return {
        "workspace_id": int(workspace_id),
        "report_date": day.isoformat(),
        "total": total,
        **counts,
        **ratios,
        "note": "" if total else "昨日无符合统计口径的人工回复",
    }


def _config(connection, settings_json) -> dict:
    settings = {**DEFAULTS, **json.loads(settings_json or "{}")}
    bot_id = int(settings.get("aiUsageReportBot") or 0)
    asset = connection.execute(
        "SELECT config FROM assets WHERE id=? AND kind='feishu'", (bot_id,)).fetchone() if bot_id else None
    app_id = str(json.loads(asset["config"] or "{}").get("appId") or "") if asset else ""
    return {
        "enabled": bool(settings["settingAiUsageReport"]),
        "time": str(settings["aiUsageReportTime"]),
        "bot_asset_id": bot_id,
        "bot_app_id": app_id,
        "chat_id": str(settings.get("aiUsageReportChat") or "").strip(),
        "chat_name": str(settings.get("aiUsageReportChatName") or "").strip(),
    }


def _yesterday(now) -> str:
    return (datetime.fromtimestamp(now, BEIJING).date() - timedelta(days=1)).isoformat()


def _card(workspace_name, stats) -> dict:
    lines = [f"分组：{workspace_name}", f"统计日期：{stats['report_date']}（北京时间）",
             f"总数：{stats['total']}", "",
             f"直接采用：{stats['direct']}（{stats['direct_ratio']}）",
             f"修改：{stats['modified']}（{stats['modified_ratio']}）",
             f"未采用：{stats['unused']}（{stats['unused_ratio']}）",
             f"未生成：{stats['not_generated']}（{stats['not_generated_ratio']}）"]
    if stats["note"]:
        lines.extend(["", stats["note"]])
    lines.extend(["", "有效样本：工作台完整发送成功的一次人工回复；已登记 AI 处理且发送前无可用建议记为未生成，已有建议按使用情况分类；文字和图片合计一次"])
    # 全部使用纯文本，不把分组名称解析成链接、@ 或其他卡片指令。
    return {
        "schema": "2.0",
        "config": {"width_mode": "default", "enable_forward": False},
        "header": {"title": {"tag": "plain_text", "content": "AI 建议回复每日采用率"},
                   "template": "blue"},
        "body": {"elements": [{"tag": "div", "text": {"tag": "plain_text", "content": "\n".join(lines)}}]},
    }


def _enqueue_today(connection, now) -> None:
    local = datetime.fromtimestamp(now, BEIJING)
    report_date = _yesterday(now)
    for workspace in connection.execute("SELECT id,name,settings FROM workspaces ORDER BY id").fetchall():
        config = _config(connection, workspace["settings"])
        if (not config["enabled"] or not config["bot_asset_id"] or not config["bot_app_id"]
                or not config["chat_id"] or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", config["time"])
                or local.strftime("%H:%M") < config["time"]):
            continue
        # 只从观察到启用的当天调度昨日；不遍历旧日期，也不复用已取消的日报。
        if connection.execute(
                "SELECT 1 FROM ai_usage_report_outbox WHERE workspace_id=? AND report_date=?",
                (workspace["id"], report_date)).fetchone():
            continue
        stats = collect_stats(connection, workspace["id"], report_date)
        connection.execute(
            "INSERT INTO ai_usage_report_outbox(workspace_id,workspace_name,report_date,report_time,"
            "bot_asset_id,bot_app_id,chat_id,chat_name,stats_json,card_json,request_id,next_attempt_at,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(workspace_id,report_date) DO NOTHING",
            (workspace["id"], workspace["name"], report_date, config["time"], config["bot_asset_id"],
             config["bot_app_id"], config["chat_id"], config["chat_name"], _json(stats),
             _json(_card(workspace["name"], stats)), str(uuid.uuid4()), now, now, now))


def _cancel_reason(connection, row, now) -> str:
    workspace = connection.execute("SELECT settings FROM workspaces WHERE id=?", (row["workspace_id"],)).fetchone()
    if not workspace:
        return "分组已删除，取消待发日报"
    config = _config(connection, workspace["settings"])
    if not config["enabled"]:
        return "每日采用率通知已关闭，取消待发日报"
    if (config["bot_asset_id"] != row["bot_asset_id"] or config["chat_id"] != row["chat_id"]
            or config["time"] != row["report_time"]):
        return "日报机器人、通知群或每日时间已更改，取消旧日报"
    if config["bot_app_id"] != row["bot_app_id"]:
        return "日报机器人应用身份已更改，取消旧日报"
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
    rows = connection.execute(
        "SELECT * FROM ai_usage_report_outbox WHERE status IN ('pending','sending')").fetchall()
    for row in rows:
        # 同一活动后端可以有多个 worker；保留正在 HTTP 中的领取，不在启动时立即重置。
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
    # 从领取到 HTTP 结果落库共用一次门禁，红绿切换会等待本次操作收尾。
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
                # 加载机器人后紧贴实际外发重核设置和 appId，HTTP 始终在事务外。
                with db.transaction() as connection:
                    current = connection.execute(
                        "SELECT * FROM ai_usage_report_outbox WHERE id=? AND status='sending' AND attempts=?",
                        (row["id"], attempts)).fetchone()
                    if not current:
                        return 0
                    now = clock()
                    reason = _cancel_reason(connection, row, now)
                    if bot.app_id != row["bot_app_id"]:
                        reason = "日报机器人应用身份已更改，取消旧日报"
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
                logger.warning("AI 采用率日报发送失败 id=%s: %s", row["id"], reason or error)
                return 0
            with db.transaction() as connection:
                saved = connection.execute(
                    "UPDATE ai_usage_report_outbox SET status='sent',message_id=?,error='',updated_at=? "
                    "WHERE id=? AND status='sending' AND attempts=?",
                    (message_id, clock(), row["id"], attempts)).rowcount
            if saved:
                logger.info("AI 采用率日报已发送 workspace=%s date=%s id=%s",
                            row["workspace_id"], row["report_date"], row["id"])
            return int(bool(saved))


def process_once(db: Database, secrets, *, clock=None, limit=10) -> int:
    """恢复队列、登记今天到点的昨日日报并发送；返回本轮确认发送成功的数量。"""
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
    # 每张日报重新经过门禁，避免一批发送跨越后端处理权交接。
    return sum(_deliver(db, secrets, row["id"], clock) for row in rows)


def recover(db: Database) -> None:
    """仅恢复已有 pending/sending；过期、超限和配置变更不会重发。"""
    with active_work() as admitted:
        if not admitted:
            return
        with _work_lock:
            with db.transaction() as connection:
                _recover(connection, time.time())


def on_start(db: Database, secrets) -> None:
    """每进程只启动一个独立后台线程，每 30 秒调度，不依赖页面访问。"""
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
                    logger.exception("AI 采用率日报后台处理失败")
                pause.wait(POLL_SECONDS)

        _thread = threading.Thread(target=run, daemon=True, name="ai-usage-report")
        _thread.start()
