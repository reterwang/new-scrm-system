"""账号状态变化的全局飞书提醒，共用群、按账号分别 @ 人。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import re
import threading
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, StrictBool

from .account_status import STATUS_LABELS, account_login_status
from .assets_api import load_feishu_bot
from .db import Database, now_ts
from .feishu import FeishuError
from .runtime_paths import active_task, public_base_url

router = APIRouter(prefix="/api")
logger = logging.getLogger("qimu.account_status_notifications")
SETTING_KEY = "accountStatusNotifications"
DEFAULTS = {"enabled": False, "botAssetId": None, "chatId": "", "chatName": "", "owners": {}}
BEIJING = timezone(timedelta(hours=8))


class ReminderSettings(BaseModel):
    enabled: StrictBool = False
    botAssetId: int | None = Field(default=None, gt=0)
    chatId: str = ""
    chatName: str = Field(default="", max_length=200)
    owners: dict[str, str] = Field(default_factory=dict)


def load_config(connection) -> dict:
    row = connection.execute("SELECT value FROM general_settings WHERE key = ?", (SETTING_KEY,)).fetchone()
    return {**DEFAULTS, **json.loads(row["value"])} if row else {**DEFAULTS, "owners": {}}


@router.get("/account-status-notifications")
def get_settings(request: Request):
    with request.app.state.db.connection() as connection:
        return load_config(connection)


@router.put("/account-status-notifications")
def save_settings(body: ReminderSettings, request: Request):
    db = request.app.state.db
    chat_id = body.chatId.strip()
    owners = {key: value.strip() for key, value in body.owners.items() if value.strip()}
    if chat_id and not re.fullmatch(r"oc_[A-Za-z0-9_-]+", chat_id):
        raise HTTPException(400, "请选择通知群")
    if any(not key.isdigit() or not re.fullmatch(r"ou_[A-Za-z0-9_-]+", value) for key, value in owners.items()):
        raise HTTPException(400, "提醒人需要从通知群成员中选择")
    if body.enabled and (not body.botAssetId or not chat_id):
        raise HTTPException(400, "启用提醒前请选择机器人和通知群")
    if body.botAssetId:
        asset = db.query_one("SELECT id FROM assets WHERE id = ? AND kind = 'feishu'", (body.botAssetId,))
        if asset is None:
            raise HTTPException(400, "所选机器人资产不存在")
        if body.enabled:
            try:
                load_feishu_bot(db, request.app.state.secrets, body.botAssetId)
            except LookupError as exc:
                raise HTTPException(400, str(exc)) from exc
    account_ids = {str(row["id"]) for row in db.query_all("SELECT id FROM accounts")}
    if not set(owners) <= account_ids:
        raise HTTPException(400, "部分账号已不存在，请刷新后重新选择提醒人")
    config = {"enabled": body.enabled, "botAssetId": body.botAssetId, "chatId": chat_id,
              "chatName": body.chatName.strip(), "owners": owners}
    now = now_ts()
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO general_settings (key,value,updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            (SETTING_KEY, json.dumps(config, ensure_ascii=False), now))
        # 目标或提醒人变更后不把旧待发提醒送往旧群；保存本身不补发当前状态。
        connection.execute("UPDATE account_status_alerts SET status='cancelled' WHERE status='pending'")
        observe_statuses(connection, now, reset_baseline=True)
    return config


def format_time(timestamp) -> str:
    return datetime.fromtimestamp(timestamp, BEIJING).strftime("%Y-%m-%d %H:%M") if timestamp else "尚未收到消息"


def observe_statuses(connection, now: int, account_ids=None, *, reset_baseline=False) -> int:
    """在登录状态写入的同一事务登记变化，后台负责发送提醒。"""
    config = load_config(connection)
    query = "SELECT * FROM accounts WHERE COALESCE(user_id,'') != ''"
    params = ()
    if account_ids is not None:
        if not account_ids:
            return 0
        query += " AND id IN (" + ",".join("?" for _ in account_ids) + ")"
        params = tuple(account_ids)
    count = 0
    for account in connection.execute(query, params).fetchall():
        state = account_login_status(account, now)
        previous = connection.execute("SELECT status FROM account_status_state WHERE account_id=?", (account["id"],)).fetchone()
        if previous and previous["status"] == state and not reset_baseline:
            continue
        connection.execute(
            "INSERT INTO account_status_state (account_id,status,changed_at) VALUES (?,?,?) "
            "ON CONFLICT(account_id) DO UPDATE SET status=excluded.status,changed_at=excluded.changed_at",
            (account["id"], state, now))
        if reset_baseline or not previous or previous["status"] == "silent" or not config["enabled"]:
            continue
        name = account["username"] or account["corp_name"] or f"账号 {account['id']}"
        content = (f"企微账号状态变更\n账号：{name}\n企微 ID：{account['user_id']}\n"
                   f"状态：{STATUS_LABELS[previous['status']]} → {STATUS_LABELS[state]}\n"
                   f"时间：{format_time(now)}\n最近收到消息：{format_time(account['last_message_received_at'])}\n"
                   f"{public_base_url('10.238.120.190', 18300)}/manager.html#accounts")
        connection.execute(
            "INSERT INTO account_status_alerts (account_id,from_status,to_status,changed_at,bot_asset_id,chat_id,"
            "mention_id,content,request_id,next_attempt_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (account["id"], previous["status"], state, now, config["botAssetId"], config["chatId"],
             config["owners"].get(str(account["id"]), ""), content, str(uuid.uuid4()), now))
        count += 1
    return count


def recover(db: Database) -> None:
    with db.transaction() as connection:
        connection.execute(
            "UPDATE account_status_alerts SET status='cancelled' WHERE status IN ('pending','sending') "
            "AND (from_status='silent' OR to_status='silent')")
        connection.execute("UPDATE account_status_alerts SET status='pending' WHERE status='sending'")
        observe_statuses(connection, now_ts())


@active_task
def process_pending(db: Database, store) -> None:
    now = now_ts()
    with db.transaction() as connection:
        observe_statuses(connection, now)
        if not load_config(connection)["enabled"]:
            return
        rows = connection.execute(
            "SELECT * FROM account_status_alerts WHERE status='pending' AND next_attempt_at<=? ORDER BY id LIMIT 10",
            (now,)).fetchall()
    for row in rows:
        with db.transaction() as connection:
            claimed = connection.execute(
                "UPDATE account_status_alerts SET status='sending',attempts=attempts+1 WHERE id=? AND status='pending'",
                (row["id"],)).rowcount
        if not claimed:
            continue
        try:
            bot = load_feishu_bot(db, store, row["bot_asset_id"])
            message_id = bot.send_text(row["chat_id"], row["content"],
                                       [row["mention_id"]] if row["mention_id"] else [], uuid=row["request_id"])
            if not message_id:
                raise FeishuError("飞书没有返回消息 ID")
        except (FeishuError, LookupError, ValueError) as exc:
            attempts = row["attempts"] + 1
            status = "failed" if attempts >= 3 else "pending"
            db.execute("UPDATE account_status_alerts SET status=?,next_attempt_at=?,error=? WHERE id=?",
                       (status, now_ts() + 30, str(exc)[:500], row["id"]))
            logger.warning("账号状态提醒发送失败 account=%s alert=%s: %s", row["account_id"], row["id"], exc)
        else:
            db.execute("UPDATE account_status_alerts SET status='sent',message_id=?,error='' WHERE id=?", (message_id, row["id"]))


def on_start(db: Database, store) -> None:
    def run():
        while True:
            try:
                process_pending(db, store)
            except Exception:
                logger.exception("账号状态提醒处理失败")
            threading.Event().wait(10)
    threading.Thread(target=run, daemon=True, name="account-status-notifications").start()
