"""新好友已完成结果提醒：完成事务登记，独立 outbox 发送，不补发历史。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
import json
import logging
import os
import re
import threading
import time
import unicodedata
import uuid
from urllib.parse import urlencode

from .assets_api import load_feishu_bot
from .db import Database
from .feishu import FeishuError
from .runtime_paths import active_work, public_base_url

logger = logging.getLogger("qimu.new_friend_notify")
BEIJING = timezone(timedelta(hours=8))
MAX_ATTEMPTS = 3
RETRY_DELAYS = (30, 60)
# 飞书 UUID 只保留一小时幂等；给请求和时钟误差留出余量。
SAFE_RETRY_SECONDS = 50 * 60
SCHEMA = """
CREATE TABLE IF NOT EXISTS new_friend_result_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL,
    source_created_at REAL NOT NULL,
    workspace_id INTEGER NOT NULL,
    account_id INTEGER NOT NULL,
    outcome TEXT NOT NULL,
    bot_asset_id INTEGER NOT NULL DEFAULT 0,
    bot_app_id TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT '',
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
    UNIQUE(session_key,source_created_at)
);
CREATE INDEX IF NOT EXISTS idx_new_friend_result_ready
    ON new_friend_result_notifications(status,next_attempt_at,id);
"""


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _md(value, limit=600) -> str:
    text = value if isinstance(value, str) else ""
    if len(text) > limit:
        text = text[:limit - 1] + "…"
    text = html.escape(text, quote=False)
    text = re.sub(r"[\\`*_{}\[\]()#+.!|~\-:]", lambda match: f"&#{ord(match[0])};", text)
    return text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def _group_id(value) -> bool:
    return isinstance(value, str) and value.startswith("R:") and 2 < len(value) <= 512 and not any(
        char.isspace() or unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)


def _completed_group(connection, session, state) -> str:
    group = connection.execute(
        "SELECT * FROM new_friend_sends WHERE session_key=? AND created_at>=? AND kind='create_group' "
        "ORDER BY id DESC LIMIT 1", (session["session_key"], session["created_at"])).fetchone()
    if not group or group["status"] != "sent":
        return ""
    result = json.loads(group["result_json"] or "{}")
    target = result.get("group_id")
    if result.get("confirmed") is not True or result.get("simulated") or not _group_id(target):
        return ""
    saved = state.get("group") or {}
    if saved and (saved.get("group_id") != target or saved.get("confirmed") is not True or saved.get("simulated")):
        return ""
    for greeting in connection.execute(
            "SELECT request_json FROM new_friend_sends WHERE session_key=? AND created_at>=? "
            "AND kind='group_greeting' AND status='sent' AND id>? ORDER BY id DESC",
            (session["session_key"], session["created_at"], group["id"])):
        request = json.loads(greeting["request_json"] or "{}")
        if request.get("group_send_id") == group["id"] and request.get("wecom_conversation_id") == target:
            return target
    return ""


def _outcome(connection, session, state, action) -> tuple[str, str]:
    if session.get("status") != "completed":
        return "", ""
    if action == "complete_group":
        target = _completed_group(connection, session, state)
        return ("group_created", target) if target else ("", "")
    if action not in {"handoff", "stop_contact", "finish"}:
        return "", ""
    # 正常的无群终点不能覆盖本轮已经发出的建群结果。
    if state.get("group") or connection.execute(
            "SELECT 1 FROM new_friend_sends WHERE session_key=? AND created_at>=? "
            "AND kind='create_group' AND status='sent' LIMIT 1",
            (session["session_key"], session["created_at"])).fetchone():
        return "", ""
    return ("handoff" if action == "handoff" else "no_action"), ""


def _card(connection, session, state, action, outcome, group_id, workspace, now) -> dict:
    classification = state.get("classification") or state.get("last_classification") or {}
    last_classification = state.get("last_classification") or classification
    intent = state.get("last_intent") or last_classification.get("intent", "")
    customer = connection.execute(
        "SELECT display_name FROM conversations WHERE account_id=? AND conversation_id=?",
        (str(session["account_id"]), session["conversation_id"])).fetchone()
    account = connection.execute("SELECT username FROM accounts WHERE id=?", (session["account_id"],)).fetchone()
    customer_name = (customer["display_name"] if customer else "") or session["peer_id"]
    account_name = (account["username"] if account else "") or session["self_user_id"]
    latest = next((item.get("content", "") for item in reversed(state.get("history") or [])
                   if item.get("role") in {"customer", "user"}), "")
    elements = [{"tag": "markdown", "content": (
        f"**客户：** {_md(customer_name, 120)}<br>**客户企微 ID：** {_md(session['peer_id'], 120)}<br>"
        f"**企微账号：** {_md(account_name, 120)}（{_md(session['self_user_id'], 120)}）<br>"
        f"**分组：** {_md(workspace['name'], 120)}<br>"
        f"**完成时间：** {datetime.fromtimestamp(now, BEIJING).strftime('%Y-%m-%d %H:%M')}（北京时间）") }]
    if outcome == "group_created":
        title, color = "拉群成功", "green"
        completion_reason = state.get("completion_reason")
        if completion_reason == "opening_timeout" or (not completion_reason and intent == "F"):
            branch = "首条话术后等待超时未收到回复，按 F 沉默分支建群。"
        elif completion_reason == "d2_timeout":
            branch = "D2 加强邀群后等待超时未收到回复，按流程建群。"
        elif completion_reason == "customer_agreed":
            branch = "加强邀群后，客户明确同意入群。"
        elif intent == "D2":
            branch = "按既定流程完成建群。"
        else:
            label = {"A": "当下明确需求", "B": "近期观望", "C": "未来需求", "D1": "同行采购"}.get(intent)
            branch = f"按 {intent}（{label}）分支建群。" if label else "按既定流程完成建群。"
        content = (f"**完成结果**<br>已确认创建客户专属群，入群招呼语已发送。<br>**群 ID：** {_md(group_id, 512)}"
                   f"<br>{branch}<br>**后续行动**<br>请在客户专属群内接待并跟进需求。")
    elif outcome == "handoff":
        title, color = "需要客服处理", "orange"
        content = ("**待人工接手**<br>客户属于 E（其他意图）分支，转交话术已发送，未创建专属群。"
                   "<br>当前仍待客服人工接手；此提醒不代表已派单或已有同事接单。"
                   "<br>**后续行动**<br>请打开原私聊核对客户问题，人工接手并回复。")
    else:
        title, color = "无需继续处理", "grey"
        reason = ("加强邀群后，客户再次明确拒绝。" if action == "stop_contact"
                  else "加强邀群后，客户再次回复，但未明确同意入群。")
        content = (f"**正常结束**<br>{reason}本轮流程已结束，未创建专属群。"
                   "<br>**处理说明**<br>本次无需继续处理，无需拉群或安排人工跟进。")
    elements.append({"tag": "markdown", "content": content})
    details = []
    for key, label in (("reason", "判断依据"), ("concern", "顾虑或问题")):
        if classification.get(key):
            details.append(f"**{label}：** {_md(classification[key])}")
    demand = classification.get("demand") or {}
    items = [f"{label}：{_md(demand[key], 200)}" for key, label in (
        ("model", "机型"), ("memory", "内存"), ("condition", "成色"), ("budget", "预算"),
        ("purchase_time", "采购时间")) if demand.get(key)]
    if items:
        details.append("**客户需求：** " + "；".join(items))
    if details:
        elements.append({"tag": "markdown", "content": "<br>".join(details)})
    elements.append({"tag": "markdown", "content": "**最后一条客户原文**<br>" + (
        _md(latest, 800) if latest else "本轮未记录客户文字回复")})
    base = public_base_url("10.238.120.190", int(os.environ.get("PORT", "18300")))

    def button(label, conversation_id):
        url = base + "/index.html?" + urlencode({"workspace": workspace["slug"], "account": session["account_id"],
                                                "conversation": conversation_id})
        return {"tag": "button", "type": "primary", "text": {"tag": "plain_text", "content": label},
                "behaviors": [{"type": "open_url", "default_url": url}]}

    elements.append(button("打开原私聊工作台", session["conversation_id"]))
    if group_id:
        group = connection.execute(
            "SELECT conversation_id FROM conversations WHERE account_id=? AND wecom_conversation_id=?",
            (str(session["account_id"]), group_id)).fetchone()
        if group:
            elements.append(button("打开客户专属群", group["conversation_id"]))
    return {"schema": "2.0", "config": {"width_mode": "default", "enable_forward": False},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": color},
            "body": {"elements": elements}}


def enqueue(connection, session_dict: dict, state_dict: dict, action: str, now: float) -> int:
    """仅在流程完成事务内登记，目标取完成时的分组设置；不查询飞书、不启动发送。"""
    session = dict(session_dict)
    outcome, group_id = _outcome(connection, session, state_dict, action)
    if not outcome:
        return 0
    workspace = connection.execute("SELECT name,slug,settings FROM workspaces WHERE id=?",
                                   (session["workspace_id"],)).fetchone()
    if not workspace:
        return 0
    settings = json.loads(workspace["settings"] or "{}")
    bot_id, chat_id = int(settings.get("newFriendResultBot") or 0), str(settings.get("newFriendResultChat") or "").strip()
    asset = connection.execute("SELECT config FROM assets WHERE id=? AND kind='feishu'", (bot_id,)).fetchone()
    app_id = str(json.loads(asset["config"] or "{}").get("appId") or "") if asset else ""
    status, error = "pending", ""
    if not bot_id or not chat_id:
        status, error = "skipped", "未配置新好友流程结果提醒机器人或通知群"
    elif not app_id:
        status, error = "skipped", "结果提醒机器人不存在或未配置应用 ID"
    card = _card(connection, session, state_dict, action, outcome, group_id, workspace, now)
    return connection.execute(
        "INSERT INTO new_friend_result_notifications(session_key,source_created_at,workspace_id,account_id,outcome,"
        "bot_asset_id,bot_app_id,chat_id,card_json,request_id,status,next_attempt_at,error,created_at,updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session_key,source_created_at) DO NOTHING",
        (session["session_key"], session["created_at"], session["workspace_id"], session["account_id"], outcome,
         bot_id, app_id, chat_id, _json(card), str(uuid.uuid4()), status, now, error, now, now)).rowcount


def _cancel_reason(connection, row) -> str:
    session = connection.execute(
        "SELECT * FROM new_friend_sessions WHERE session_key=? AND created_at=?",
        (row["session_key"], row["source_created_at"])).fetchone()
    if not session or session["status"] != "completed":
        return "原流程已清除或不再是已完成状态，取消结果提醒"
    account = connection.execute(
        "SELECT a.user_id,wa.workspace_id,w.settings FROM accounts a "
        "LEFT JOIN workspace_accounts wa ON wa.account_id=a.id LEFT JOIN workspaces w ON w.id=wa.workspace_id "
        "WHERE a.id=?", (row["account_id"],)).fetchone()
    if (session["workspace_id"] != row["workspace_id"] or session["account_id"] != row["account_id"]
            or not account or account["workspace_id"] != row["workspace_id"]
            or account["user_id"] != session["self_user_id"]):
        return "账号身份或所属分组已更改，取消结果提醒"
    settings = json.loads(account["settings"] or "{}")
    if not settings.get("settingNewFriend"):
        return "新好友自动建群功能已关闭，取消结果提醒"
    if (int(settings.get("newFriendResultBot") or 0) != row["bot_asset_id"]
            or str(settings.get("newFriendResultChat") or "").strip() != row["chat_id"]):
        return "通知目标已更改，取消待发提醒"
    asset = connection.execute("SELECT config FROM assets WHERE id=? AND kind='feishu'", (row["bot_asset_id"],)).fetchone()
    if not asset or json.loads(asset["config"] or "{}").get("appId") != row["bot_app_id"]:
        return "通知机器人身份已更改，取消待发提醒"
    return ""


def _outside_retry_window(row, now) -> bool:
    return row["attempts"] > 0 and (row["first_attempt_at"] is None
                                   or now - row["first_attempt_at"] >= SAFE_RETRY_SECONDS)


def _review_error(row) -> str:
    return (row["error"] + "；" if row["error"] else "") + "上次发送结果未确认，已停止自动重试，请人工核对飞书消息"


def _deliver(db, secrets, notification_id, clock) -> int:
    with active_work() as admitted:
        if not admitted:
            return 0
        now = clock()
        with db.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM new_friend_result_notifications WHERE id=? AND status='pending' AND next_attempt_at<=?",
                (notification_id, now)).fetchone()
            if not row:
                return 0
            reason = _cancel_reason(connection, row)
            if reason or _outside_retry_window(row, now) or row["attempts"] >= MAX_ATTEMPTS:
                connection.execute(
                    "UPDATE new_friend_result_notifications SET status=?,error=?,updated_at=? WHERE id=?",
                    ("cancelled" if reason else "needs_review", reason or _review_error(row), now, row["id"]))
                return 0
            first_attempt_at = row["first_attempt_at"] if row["first_attempt_at"] is not None else now
            connection.execute(
                "UPDATE new_friend_result_notifications SET status='sending',attempts=attempts+1,"
                "first_attempt_at=COALESCE(first_attempt_at,?),updated_at=? WHERE id=?", (now, now, row["id"]))
        try:
            bot = load_feishu_bot(db, secrets, row["bot_asset_id"])
            # 加载密钥/机器人后紧贴 HTTP 再核对一次，不能把旧提醒发给同资产下的新 appId。
            with db.transaction() as connection:
                reason = _cancel_reason(connection, row)
                if bot.app_id != row["bot_app_id"]:
                    reason = "通知机器人身份已更改，取消待发提醒"
                expired = clock() - first_attempt_at >= SAFE_RETRY_SECONDS
                if reason or expired:
                    connection.execute(
                        "UPDATE new_friend_result_notifications SET status=?,error=?,updated_at=? WHERE id=?",
                        ("cancelled" if reason else "needs_review", reason or _review_error(row), clock(), row["id"]))
                    return 0
            message_id = bot.send_card(row["chat_id"], json.loads(row["card_json"]), uuid=row["request_id"])
            if not message_id:
                raise FeishuError("飞书没有返回消息 ID")
        except Exception as exc:
            attempts, now = row["attempts"] + 1, clock()
            expired = now - first_attempt_at >= SAFE_RETRY_SECONDS
            status = "needs_review" if expired else "failed" if attempts >= MAX_ATTEMPTS else "pending"
            error = str(exc)[:500] or type(exc).__name__
            if expired:
                error += "；发送结果未确认，已停止自动重试，请人工核对飞书消息"
            with db.transaction() as connection:
                connection.execute(
                    "UPDATE new_friend_result_notifications SET status=?,next_attempt_at=?,error=?,updated_at=? WHERE id=?",
                    (status, now + RETRY_DELAYS[min(attempts - 1, 1)], error, now, row["id"]))
            logger.warning("新好友结果提醒发送失败 id=%s: %s", row["id"], error)
            return 0
        with db.transaction() as connection:
            connection.execute(
                "UPDATE new_friend_result_notifications SET status='sent',message_id=?,error='',updated_at=? "
                "WHERE id=? AND status='sending'", (message_id, clock(), row["id"]))
        return 1


def process_once(db: Database, secrets, *, clock=None, limit=10) -> int:
    """单次处理到期提醒；检查点、HTTP 和结果落库共享同一次活动锁。"""
    clock = clock or time.time
    with active_work() as admitted:
        if not admitted:
            return 0
        rows = db.query_all(
            "SELECT id FROM new_friend_result_notifications WHERE status='pending' AND next_attempt_at<=? "
            "ORDER BY id LIMIT ?", (clock(), limit))
    return sum(_deliver(db, secrets, row["id"], clock) for row in rows)


def recover(db: Database) -> None:
    """只恢复已有队列；长期中断或用尽次数的在途请求必须人工核对。"""
    with active_work() as admitted:
        if not admitted:
            return
        now = time.time()
        with db.transaction() as connection:
            rows = connection.execute(
                "SELECT * FROM new_friend_result_notifications WHERE status='sending' "
                "OR (status='pending' AND attempts>0)").fetchall()
            for row in rows:
                if _outside_retry_window(row, now) or row["attempts"] >= MAX_ATTEMPTS:
                    connection.execute(
                        "UPDATE new_friend_result_notifications SET status='needs_review',error=?,updated_at=? WHERE id=?",
                        (_review_error(row), now, row["id"]))
                elif row["status"] == "sending":
                    connection.execute(
                        "UPDATE new_friend_result_notifications SET status='pending',next_attempt_at=?,updated_at=? WHERE id=?",
                        (now, now, row["id"]))


def on_start(db: Database, secrets) -> None:
    """每进程启动独立轮询；激活时由 main 单独调用 recover。"""
    def run():
        while True:
            try:
                process_once(db, secrets)
            except Exception:
                logger.exception("新好友结果提醒后台处理失败")
            threading.Event().wait(2)
    threading.Thread(target=run, daemon=True, name="new-friend-result-notifications").start()
