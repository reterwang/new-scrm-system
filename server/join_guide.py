"""进群指引：客户问「怎么进群」时，自动发两张图片（进群申请指引和资源顾问的企微码）。

触发方式和旧客服系统一致，三个条件同时满足才发送：
- 只在私聊里生效；
- 这个会话里，我方最近发过的消息里有一条包含「欢迎语关键词」（默认是「贸易群的流程」）；
- 客户之后发来的消息里包含任意一个「进群关键词」（例如「怎么进群」「侠客联盟」）。

每发一次新的欢迎语算一次新的咨询，可以再触发一次；同一次咨询里客户问两遍只发一次。
发送时不带文字，两张图片依次发出。

这个功能不经过 AI，也不会影响 AI 建议回复。
"""
from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from typing import Any

from .db import Database, now_ts
from .settings import workspace_settings_for_account
from .wecom import send_image
from .runtime_paths import MEDIA_DIR, DEFAULT_IMAGE_DIR, active_task

logger = logging.getLogger("qimu.join_guide")

# 默认的欢迎语关键词和进群关键词，和旧客服系统现场使用的一致
DEFAULT_WELCOME_KEYWORD = "贸易群的流程"
DEFAULT_JOIN_KEYWORDS = ["怎么进群", "进贸易群", "怎么加群贸易", "如何进群", "怎么加入贸易群", "贸易群怎么进", "侠客联盟"]
# 默认的两张图片：(data/media 里的文件名, static/default-images 里的文件名)
DEFAULT_IMAGES = (("join-group-guide-1.png", "join-group-guide-1.png"),
                  ("join-group-guide-2.png", "join-group-guide-2.png"))
# 两张图片之间的间隔（秒）
IMAGE_GAP_SECONDS = 1.0

_send_lock = threading.Lock()
_running_sends: set[int] = set()


def ensure_default_images() -> None:
    """把自带的两张默认图片复制到 data/media。已经有了时不覆盖。"""
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    for media_name, source_name in DEFAULT_IMAGES:
        target = MEDIA_DIR / media_name
        if not target.exists():
            shutil.copyfile(DEFAULT_IMAGE_DIR / source_name, target)


def settings_of(db: Database, account_id: int) -> dict[str, Any]:
    """这个账号所属分组的进群指引设置。"""
    return workspace_settings_for_account(db, account_id)


def split_keywords(value: Any) -> list[str]:
    """关键词设置转成列表：每一行一个关键词，去掉空行。"""
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return [line.strip() for line in str(value or "").splitlines() if line.strip()]


def welcome_row(db: Database, conversation_id: str, keyword: str,
                before_row_id: int | None = None) -> dict[str, Any] | None:
    """客户触发消息之前，我方最近一条包含欢迎语关键词的消息。"""
    boundary = " AND id < ?" if before_row_id is not None else ""
    params = (conversation_id, keyword, before_row_id) if before_row_id is not None else (conversation_id, keyword)
    row = db.query_one(
        "SELECT id, message_id, received_at, content FROM messages "
        "WHERE conversation_id = ? AND direction = 'out' AND instr(content, ?) > 0" + boundary +
        " ORDER BY id DESC LIMIT 1", params)
    return dict(row) if row else None


def trigger_row(db: Database, message: dict[str, Any]):
    return db.query_one("SELECT id FROM messages WHERE conversation_id = ? AND message_id = ?",
                        (message["conversation_id"], message["message_id"]))


def already_sent(db: Database, conversation_id: str, welcome_id: int) -> bool:
    """这次咨询（以那条欢迎语为准）是否已经发过图片。"""
    return bool(db.query_one(
        "SELECT 1 FROM join_guide_sends WHERE conversation_id = ? AND welcome_message_id = ?",
        (conversation_id, welcome_id)))


def should_send(db: Database, message: dict[str, Any]) -> tuple[bool, str]:
    """是否应该发送进群指引，以及原因。只做判断，不发送。"""
    conversation_id = message["conversation_id"]
    if message["direction"] != "in" or message["message_type"] not in ("text", "rich_text"):
        return False, ""
    # 只在私聊里生效。按会话类型判断，不看会话 ID 的样子
    if message.get("conversation_type", "private") != "private":
        return False, ""
    settings = settings_of(db, message["account_id"])
    if not settings["settingJoinGuide"]:
        return False, ""
    content = (message["content"] or "").strip()
    if not content:
        return False, ""
    keywords = split_keywords(settings["joinGuideKeywords"])
    if not any(keyword in content for keyword in keywords):
        return False, ""
    trigger = trigger_row(db, message)
    if not trigger:
        return False, ""
    welcome = welcome_row(db, conversation_id, (settings["joinGuideWelcomeKeyword"] or "").strip(), trigger["id"])
    if not welcome:
        return False, "没有找到包含欢迎语关键词的我方消息"
    if already_sent(db, conversation_id, int(welcome["id"])):
        return False, "这次咨询已经发过"
    return True, ""


def start_send(db: Database, message: dict[str, Any], welcome_id: int, send_id: int) -> None:
    """只在提交之后注册线程，同一登记在本进程始终只有一个发送线程。"""
    with _send_lock:
        if send_id in _running_sends:
            return
        _running_sends.add(send_id)
    try:
        threading.Thread(target=send, args=(db, message, welcome_id, send_id),
                         daemon=True, name="join-guide").start()
    except BaseException:
        with _send_lock:
            _running_sends.discard(send_id)
        raise


def send(db: Database, message: dict[str, Any], welcome_id: int, send_id: int | None = None) -> int:
    """按持久化计划从 sent_count 续发，间隔和待机等待均在处理权锁外。"""
    sent = 0
    try:
        while True:
            plan = pending_send(db, message, welcome_id, send_id)
            if plan is None:
                time.sleep(0.5)
                continue
            if plan is False:
                return sent
            send_id, payload, index = plan
            if sent:
                time.sleep(IMAGE_GAP_SECONDS)
            outcome = send_one(db, payload["message"], welcome_id, send_id, index, payload["images"][index])
            if outcome is None:
                time.sleep(0.5)
                continue
            if not outcome:
                return sent
            sent += 1
    except Exception as exc:
        logger.exception("进群指引线程失败 send=%s", send_id)
        if send_id is not None:
            while send_failed(db, send_id, exc) is None:
                time.sleep(0.5)
        return sent
    finally:
        if send_id is not None:
            with _send_lock:
                _running_sends.discard(send_id)


@active_task
def pending_send(db: Database, message: dict[str, Any], welcome_id: int, send_id: int | None = None):
    """读取已绑定的原文和图片计划，终态及历史任务不自动发送。"""
    if send_id is None:
        row = db.query_one("SELECT * FROM join_guide_sends WHERE conversation_id = ? AND welcome_message_id = ?",
                           (message["conversation_id"], welcome_id))
    else:
        row = db.query_one("SELECT * FROM join_guide_sends WHERE id = ?", (send_id,))
    if not row or row["state"] != "pending" or not row["payload"]:
        return False
    payload = json.loads(row["payload"])
    index = int(row["sent_count"])
    if index >= len(payload["images"]):
        db.execute("UPDATE join_guide_sends SET state = 'done', updated_at = ? WHERE id = ?",
                   (now_ts(), row["id"]))
        return False
    return int(row["id"]), payload, index


@active_task
def send_one(db: Database, message: dict[str, Any], welcome_id: int, send_id: int, index: int, name: str) -> bool:
    """先提交 sending，再外发，成功后的聊天记录与进度共用一个事务。"""
    with db.transaction():
        row = db.query_one("SELECT * FROM join_guide_sends WHERE id = ?", (send_id,))
        if not row or row["state"] != "pending" or int(row["sent_count"]) != index:
            return False
        payload = json.loads(row["payload"])
        if payload["images"][index] != name:
            return False
        # 账号合并后按原消息行重新读取归属，持久化快照只用于保留原始消息内容。
        current = db.query_one(
            "SELECT m.message_id, m.conversation_id, c.wecom_conversation_id, a.* FROM messages m "
            "JOIN conversations c ON c.conversation_id = m.conversation_id "
            "JOIN accounts a ON a.id = c.account_id WHERE m.id = ?",
            (payload["message_row_id"],),
        )
        path = MEDIA_DIR / name
        if not current or not path.is_file():
            error = f"进群指引的图片不存在：{name}" if current else "进群指引的触发消息或账号不存在"
            db.execute("UPDATE join_guide_sends SET state = 'failed', error = ?, updated_at = ? WHERE id = ?",
                       (error, now_ts(), send_id))
            return False
        account = dict(current)
        conversation_id = current["conversation_id"]
        db.execute("UPDATE join_guide_sends SET state = 'sending', error = '', updated_at = ? WHERE id = ?",
                   (now_ts(), send_id))
    try:
        send_image(account["node_ip"], int(account["client_id"]), current["wecom_conversation_id"], path,
                   http_port=account["http_port"])
        with db.transaction():
            record_sent(db, account, conversation_id, name, current["message_id"])
            state = "done" if index + 1 == len(payload["images"]) else "pending"
            db.execute("UPDATE join_guide_sends SET sent_count = ?, state = ?, error = '', updated_at = ? WHERE id = ?",
                       (index + 1, state, now_ts(), send_id))
        return True
    except Exception as exc:
        # 微灵失败或成功后落库失败时，外部发送结果均可能已生效。
        send_failed(db, send_id, exc)
        logger.warning("进群指引发送需核对 send=%s：%s（已确认 %d 张）", send_id, exc, index)
        return False


@active_task
def send_failed(db: Database, send_id: int, exc: Exception) -> bool:
    db.execute(
        "UPDATE join_guide_sends SET state = CASE WHEN state = 'sending' THEN 'needs_review' ELSE 'failed' END, "
        "error = ?, updated_at = ? WHERE id = ? AND state IN ('pending', 'sending')",
        (str(exc), now_ts(), send_id),
    )
    return True


def record_sent(db: Database, account: dict, conversation_id: str, image_file: str, reply_to: str) -> None:
    """把发出的图片记入聊天记录，工作台里能看到。"""
    message_id = "join-guide-" + reply_to + "-" + image_file
    # 图片和会话的摘要、版本号一起写入
    with db.connection() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO messages (message_id, conversation_id, account_id, client_id, conversation_type, sender_id, "
            "sender_name, receiver_id, content, content_type, message_type, event_type, direction, send_time, received_at, "
            "raw_json, image_file, mentions, created_at) "
            "VALUES (?, ?, ?, ?, 'private', ?, ?, '', '', '', 'image', '', 'out', ?, ?, ?, ?, NULL, ?)",
            (message_id, conversation_id, account["id"], account["client_id"], account["user_id"], account["username"] or "",
             now_ts(), now_ts(), json.dumps({"join_guide": reply_to}, ensure_ascii=False), image_file, now_ts()))
        connection.execute("UPDATE conversations SET last_message = '[图片]', last_message_at = ?, updated_at = ?, "
                           "message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ?",
                           (now_ts(), now_ts(), conversation_id))


@active_task
def on_new_message(db: Database, message: dict[str, Any]) -> None:
    """客户发来一条消息后，在后台线程里发送，不拖慢微灵回调。"""
    with db.transaction():
        ok, reason = should_send(db, message)
        if not ok:
            if reason == "没有找到包含欢迎语关键词的我方消息":
                logger.info("进群指引：客户问了进群，但我方还没有发过欢迎语，不发送 conversation=%s", message["conversation_id"])
            return
        conversation_id = message["conversation_id"]
        settings = settings_of(db, message["account_id"])
        trigger = trigger_row(db, message)
        welcome = welcome_row(db, conversation_id, (settings["joinGuideWelcomeKeyword"] or "").strip(), trigger["id"])
        payload = json.dumps({"message_row_id": trigger["id"], "message": message,
                              "images": list(settings["joinGuideImages"])}, ensure_ascii=False)
        with db.connection() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO join_guide_sends "
                "(conversation_id, welcome_message_id, account_id, sent_count, payload, state, created_at, updated_at) "
                "VALUES (?, ?, ?, 0, ?, 'pending', ?, ?)",
                (conversation_id, int(welcome["id"]), int(message["account_id"]), payload, now_ts(), now_ts()))
            if not cursor.rowcount:
                return
            send_id = int(cursor.lastrowid)
        db.after_commit(lambda: start_send(db, message, int(welcome["id"]), send_id))


_monitor_started = False


def on_start(db: Database) -> None:
    """低频补扫已登记的待办，覆盖提交后线程启动失败的情况。"""
    global _monitor_started
    with _send_lock:
        if _monitor_started:
            return
        _monitor_started = True
    try:
        threading.Thread(target=monitor_pending, args=(db,), daemon=True, name="join-guide-recovery").start()
    except BaseException:
        with _send_lock:
            _monitor_started = False
        raise


def monitor_pending(db: Database) -> None:
    while True:
        time.sleep(5)
        try:
            resume_pending(db)
        except Exception:
            logger.exception("进群指引待办扫描失败")


@active_task
def resume_pending(db: Database) -> None:
    """仅扫描新登记的 pending；正在外发的任务由 activation 恢复核对。"""
    with db.transaction():
        rows = db.query_all("SELECT * FROM join_guide_sends WHERE state = 'pending' AND payload <> ''")
        for row in rows:
            try:
                payload = json.loads(row["payload"])
                images = payload["images"]
                message = payload["message"]
                if int(row["sent_count"]) >= len(images):
                    db.execute("UPDATE join_guide_sends SET state = 'done', updated_at = ? WHERE id = ?",
                               (now_ts(), row["id"]))
                    continue
                int(payload["message_row_id"])
            except (ValueError, TypeError, KeyError) as exc:
                send_failed(db, int(row["id"]), exc)
                continue
            db.after_commit(lambda m=message, w=int(row["welcome_message_id"]), s=int(row["id"]):
                            start_send(db, m, w, s))


@active_task
def recover(db: Database) -> None:
    """生效时隔离外发结果不明的记录，再恢复持久化的未完成发送计划。"""
    ensure_default_images()
    with db.transaction():
        db.execute("DELETE FROM join_guide_sends WHERE state = 'legacy' AND sent_count = 0")
        db.execute("UPDATE join_guide_sends SET state = 'needs_review', "
                   "error = '上次发送未确认结果，请人工核对', updated_at = ? WHERE state = 'sending'", (now_ts(),))
        resume_pending(db)
