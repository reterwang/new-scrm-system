"""消息群提醒：客户发来消息后，往飞书群发一张卡片并 @ 相关同事。

SKU 补全的提醒是补全流程的一部分，只提醒识别出商品的批次。这个功能和它无关：
只负责「有消息进来，需要有人去看」。两个功能各自有开关和通知设置，可以只开其中一个。

流程和自由市场系统一致：
- 客户连续发消息时合批：每来一条就重新计时，等 15 秒没有新消息后，把它们当作一批；
- 提醒延迟从这批最后一条消息算起，到期后发一张卡片，带上客户的原话和「打开工作台」的按钮；
- @ 的人由设置决定：固定的成员，以及每个企微账号各自对应的人（账号所有者）；
- 发送前再核对一次：功能还开着、会话还在作用范围内、通知群没有换。不满足时这张卡片不再发送。

它不回复客户，只是提醒客服去看。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any

from .db import Database, now_ts
from .runtime_paths import active_task, backend_is_active
from .feishu import FeishuBot
from .conversation_identity import wecom_id_of, wecom_id_of_message, workspace_link
from .settings import feature_applies_to, workspace_settings_for_account

logger = logging.getLogger("qimu.notify")

# 客户连续发消息时，等这么久没有新消息才把这一批一起提醒
QUIET_SECONDS = 15
# 一张卡片里最多显示这么多条客户消息
CARD_MESSAGES_LIMIT = 10
# 发送失败后隔多久再试（秒），最多试这么多次
RETRY_SECONDS = 60
MAX_ATTEMPTS = 3
# 只有文字和图片会触发提醒。带 @ 的文字消息微灵标为 rich_text，也算文字
TRIGGER_TYPES = ("text", "rich_text", "image")


def md(value: Any, limit: int = 2000) -> str:
    """转成卡片里的文字：转义特殊字符，换行显示成换行。"""
    text = str(value if isinstance(value, str) else "")[:limit]
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"[\*~>\[\]\(\)#:_`]", lambda match: f"&#{ord(match.group(0))};", text)
    return text.replace("\n", "<br>")


# ---------- 判断是否提醒 ----------

def would_notify(db: Database, message: dict[str, Any]) -> bool:
    """消息群提醒是否会处理这条消息：只做判断，不发提醒。

    每次调用都重新读取这个账号所属分组的设置，所以分组设置保存后立即生效。
    """
    if message["direction"] != "in" or message["message_type"] not in TRIGGER_TYPES or not message["message_id"]:
        return False
    settings = workspace_settings_for_account(db, message["account_id"], with_whitelist=True)
    # 作用范围决定提醒哪些会话：私聊、全部群聊，或白名单里的群。按企微的真实会话 ID 判断
    return bool(settings["settingNotify"]) and feature_applies_to(settings, "notifyScope", wecom_id_of_message(message))


# ---------- 卡片 ----------

def message_lines(db: Database, conversation_id: str, message_ids: list[str]) -> list[str]:
    """这批客户消息在卡片里的样子：发送人和内容。图片显示成「[图片]」。"""
    rows = db.query_all(
        "SELECT message_id, sender_name, sender_id, message_type, content, mentions, image_file FROM messages "
        "WHERE conversation_id = ? AND message_id IN (%s) ORDER BY id" % ",".join("?" for _ in message_ids),
        (conversation_id, *message_ids))
    lines: list[str] = []
    for row in rows:
        sender = row["sender_name"] or row["sender_id"] or "客户"
        if row["message_type"] == "image":
            body = "[图片]"
        else:
            body = row["content"] or ""
        lines.append(f"{md(sender)}：{md(body) if body else '[消息]'}")
    return lines


def conversation_title(db: Database, conversation_id: str) -> str:
    """会话的名称：群聊用群名，私聊用对方的名称。"""
    row = db.query_one("SELECT display_name, conversation_type FROM conversations WHERE conversation_id = ?", (conversation_id,))
    if not row:
        return "客户消息"
    name = (row["display_name"] or "").strip()
    if row["conversation_type"] == "private":
        return name or "私聊消息"
    return name or "群聊消息"


def at_open_ids(settings: dict, account_id: int) -> list[str]:
    """这张卡片要 @ 的飞书成员（open_id）：固定的成员，加上这个账号对应的人。"""
    ids: list[str] = []
    if settings["notifyAtMembers"]:
        ids.extend(item["openId"] for item in settings["notifyMembers"] if item.get("openId"))
    if settings["notifyAtOwner"]:
        owner = settings["notifyOwners"].get(str(account_id))
        if owner:
            ids.append(owner)
    return list(dict.fromkeys(ids))


def notification_card(db: Database, conversation_id: str, account_id: int, message_ids: list[str],
                      at_ids: list[str], url: str, count: int) -> dict:
    """飞书通知群里的卡片：@ 的人、会话名称、客户的原话、打开工作台的按钮。"""
    mentions = " ".join(f'<at id={open_id}></at>' for open_id in at_ids)
    lines = message_lines(db, conversation_id, message_ids)
    shown = lines[:CARD_MESSAGES_LIMIT]
    more = f"<br>还有 {len(lines) - CARD_MESSAGES_LIMIT} 条消息，请在工作台查看" if len(lines) > CARD_MESSAGES_LIMIT else ""
    elements: list[dict] = []
    if mentions:
        elements.append({"tag": "markdown", "content": mentions})
    elements.append({"tag": "markdown", "content": f"**{md(conversation_title(db, conversation_id))}**（{count} 条消息）"})
    elements.append({"tag": "column_set", "background_style": "grey-100", "columns": [
        {"tag": "column", "width": "weighted", "weight": 1, "elements": [
            {"tag": "markdown", "content": "<br>".join(shown) + more},
        ]},
    ]})
    if url:
        elements.append({"tag": "button", "type": "primary", "width": "fill",
                         "text": {"tag": "plain_text", "content": "打开工作台查看"},
                         "behaviors": [{"type": "open_url", "default_url": url}]})
    return {"schema": "2.0", "config": {"width_mode": "default", "enable_forward": False},
            "header": {"title": {"tag": "plain_text", "content": "新消息提醒"}, "template": "orange"},
            "body": {"elements": elements}}


# ---------- 批次 ----------

@active_task
def on_new_message(db: Database, message: dict[str, Any]) -> None:
    """客户发来一条消息后，把它加入这个会话正在积累的批次。不满足条件时什么都不做。"""
    if not would_notify(db, message):
        return
    conversation_id = message["conversation_id"]
    account_id = int(message["account_id"])
    now = now_ts()
    # 记下这批提醒要发到哪里：之后分组换了通知群，这批提醒不再发送
    settings = workspace_settings_for_account(db, account_id, with_whitelist=True)
    asset_id = int(settings["notifyAsset"] or 0)
    chat_id = str(settings["notifyChat"] or "")
    # 只并入目标相同的等待批次。分组换过通知群或机器人时，旧批次到期后会取消；
    # 新消息不能并进去，否则会跟着一起被取消，所以另起一个发给新群的批次
    row = db.query_one(
        "SELECT id, message_ids FROM notify_batches WHERE conversation_id = ? AND status = 'waiting' "
        "AND asset_id = ? AND chat_id = ?", (conversation_id, asset_id, chat_id))
    if row:
        ids = json.loads(row["message_ids"])
        if message["message_id"] in ids:
            return
        ids.append(message["message_id"])
        db.execute("UPDATE notify_batches SET message_ids = ?, ready_at = ?, updated_at = ? WHERE id = ?",
                   (json.dumps(ids, ensure_ascii=False), now + QUIET_SECONDS, now, row["id"]))
        return
    db.execute(
        "INSERT INTO notify_batches (conversation_id, account_id, message_ids, asset_id, chat_id, status, ready_at, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 'waiting', ?, ?, ?)",
        (conversation_id, account_id, json.dumps([message["message_id"]], ensure_ascii=False), asset_id, chat_id,
         now + QUIET_SECONDS, now, now))


@active_task
def due_batches(db: Database) -> list:
    """到了发送时间、还没有发出去的批次。"""
    return db.query_all(
        "SELECT * FROM notify_batches WHERE status IN ('waiting', 'failed') AND ready_at <= ? AND next_attempt_at <= ? "
        "ORDER BY ready_at, id LIMIT 50", (now_ts(), now_ts()))


def process_once(db: Database, store) -> int:
    """处理一批到期的批次。返回这次发送了多少张卡片。"""
    if not backend_is_active():
        return 0
    sent = 0
    for row in due_batches(db) or []:
        sent += process_batch(db, store, row) or 0
    return sent


@active_task
def process_batch(db: Database, store, row) -> int:
    """领取和发送同批消息，异常落库也在当前批次的活动锁内。"""
    now = now_ts()
    with db.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        claimed = connection.execute(
            "UPDATE notify_batches SET status = 'sending', updated_at = ? "
            "WHERE id = ? AND status IN ('waiting', 'failed') AND ready_at <= ? AND next_attempt_at <= ?",
            (now, row["id"], now, now)).rowcount
        current = connection.execute("SELECT * FROM notify_batches WHERE id = ?", (row["id"],)).fetchone() if claimed else None
    if not claimed:
        return 0
    try:
        return int(bool(handle(db, store, current)))
    except Exception as exc:
        logger.warning("消息群提醒发送失败 id=%s: %s", row["id"], exc)
        attempts = int(current["attempts"]) + 1
        # 失败后隔一段时间再试；试了多次都不行就停下，原因留在批次记录里
        status = "done" if attempts >= MAX_ATTEMPTS else "failed"
        db.execute("UPDATE notify_batches SET status = ?, attempts = ?, error = ?, next_attempt_at = ?, updated_at = ? WHERE id = ?",
                   (status, attempts, str(exc)[:500], now_ts() + RETRY_SECONDS, now_ts(), row["id"]))
    return 0


@active_task
def handle(db: Database, store, row) -> bool:
    """处理一个批次。发送前核对设置；不需要发送时把批次标记为完成。返回是否发出了卡片。"""
    batch_id = int(row["id"])
    conversation_id = row["conversation_id"]
    account_id = int(row["account_id"])
    # 处理时再读一次设置：等待期间分组可能改了设置。作用范围按企微的真实会话 ID 判断
    settings = workspace_settings_for_account(db, account_id, with_whitelist=True)
    if not settings["settingNotify"] or not feature_applies_to(settings, "notifyScope", wecom_id_of(db, conversation_id) or ""):
        db.execute("UPDATE notify_batches SET status = 'done', error = '', updated_at = ? WHERE id = ?", (now_ts(), batch_id))
        return False
    # 提醒延迟从这批最后一条消息算起
    message_ids = json.loads(row["message_ids"])
    last = db.query_one(
        "SELECT MAX(received_at) AS at FROM messages WHERE conversation_id = ? AND message_id IN (%s)"
        % ",".join("?" for _ in message_ids), (conversation_id, *message_ids))
    due = int(last["at"] or 0) + int(settings["notifyDelayMinutes"]) * 60
    if due > now_ts():
        db.execute("UPDATE notify_batches SET status = 'waiting', ready_at = ?, updated_at = ? WHERE id = ?",
                   (due, now_ts(), batch_id))
        return False
    if not settings["notifyChat"] or not int(settings["notifyAsset"] or 0):
        # 打开了功能但没有选通知群：没有地方可发，这个批次不再提醒
        db.execute("UPDATE notify_batches SET status = 'done', error = '', updated_at = ? WHERE id = ?", (now_ts(), batch_id))
        return False
    # 登记之后分组换了机器人或通知群：这批提醒是给原来那个群的，不再发送
    if int(row["asset_id"]) != int(settings["notifyAsset"]) or row["chat_id"] != settings["notifyChat"]:
        logger.info("消息群提醒：通知群已更改，取消等待中的提醒 id=%s", batch_id)
        db.execute("UPDATE notify_batches SET status = 'done', error = '', updated_at = ? WHERE id = ?", (now_ts(), batch_id))
        return False
    bot = load_bot(db, store, int(settings["notifyAsset"]))
    at_ids = at_open_ids(settings, account_id)
    card = notification_card(db, conversation_id, account_id, message_ids, at_ids,
                             workspace_link(db, account_id, conversation_id), len(message_ids))
    bot.send_card(settings["notifyChat"], card)
    db.execute("UPDATE notify_batches SET status = 'done', error = '', updated_at = ? WHERE id = ?", (now_ts(), batch_id))
    return True


def load_bot(db: Database, store, asset_id: int) -> FeishuBot:
    """按资产 ID 取出一个飞书机器人。"""
    from .assets_api import load_feishu_bot
    return load_feishu_bot(db, store, asset_id)


@active_task
def recover(db: Database) -> None:
    """首次生效或切换生效时，由 main 在活动锁内恢复中断批次。"""
    db.execute("UPDATE notify_batches SET status = 'failed', updated_at = ? WHERE status = 'sending'", (now_ts(),))


def on_start(db: Database, store) -> None:
    """每个进程启动一次轮询，生效恢复由 main 单独调用 recover。"""

    def loop() -> None:
        while True:
            try:
                handled = process_once(db, store)
            except Exception as exc:
                logger.warning("消息群提醒后台任务出错：%s", exc)
                handled = 0
            time.sleep(0.2 if handled else 1)

    threading.Thread(target=loop, daemon=True, name="notify-worker").start()
