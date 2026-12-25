"""消息落库后的可靠功能登记。网络工作由各功能在提交后启动。"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from typing import Any

from .db import Database, now_ts
from .runtime_paths import active_task, active_work

FEATURES = ("ai", "sku", "notify", "join_guide", "new_friend")

logger = logging.getLogger("qimu.message_dispatch")

# 仅保留功能登记需要的普通消息字段，避免复制原始报文和图片下载凭据。
_MESSAGE_FIELDS = (
    "message_row_id", "message_id", "conversation_id", "wecom_conversation_id",
    "account_id", "client_id", "conversation_type", "sender_id", "sender_name",
    "receiver_id", "content", "content_type", "message_type", "event_type",
    "direction", "send_time", "received_at", "mentions", "created_at",
)

# 先按当前消息归属找出每个会话、每个功能的队首。队首退避期间也不能越过。
_DUE_SQL = """
    SELECT d.id
    FROM message_dispatch d
    JOIN messages m ON m.id = d.message_row_id
    WHERE d.status = 'pending' AND d.next_attempt_at <= ?
      AND NOT EXISTS (
          SELECT 1 FROM message_dispatch earlier
          JOIN messages previous ON previous.id = earlier.message_row_id
          WHERE earlier.status = 'pending' AND earlier.feature = d.feature
            AND previous.conversation_id = m.conversation_id
            AND earlier.message_row_id < d.message_row_id
      )
"""

_REFRESH_SQL = """
    SELECT m.id AS message_row_id, m.message_id, c.conversation_id,
           c.wecom_conversation_id, c.account_id,
           COALESCE(c.client_id, m.client_id) AS client_id,
           c.conversation_type, m.sender_id, m.sender_name, m.receiver_id,
           m.content, m.content_type, m.message_type, m.event_type, m.direction,
           m.send_time, m.received_at, m.mentions, m.created_at
    FROM messages m
    JOIN conversations c ON c.conversation_id = m.conversation_id
    WHERE m.id = ?
"""

_worker_lock = threading.Lock()
_worker: threading.Thread | None = None


def _snapshot(message: dict[str, Any]) -> str:
    return json.dumps(
        {key: message[key] for key in _MESSAGE_FIELDS if key in message},
        ensure_ascii=False,
    )


def enqueue(connection: sqlite3.Connection, message: dict[str, Any]) -> None:
    """在消息插入的同一事务内登记各项任务，重复回调不会重新登记。"""
    if message.get("direction") != "in" or not str(message.get("message_id") or "").strip():
        return
    snapshot = _snapshot(message)
    now = now_ts()
    connection.executemany(
        "INSERT OR IGNORE INTO message_dispatch "
        "(message_row_id, feature, message_json, status, attempts, next_attempt_at, error, created_at, updated_at) "
        "VALUES (?, ?, ?, 'pending', 0, 0, '', ?, ?)",
        [(message["message_row_id"], feature, snapshot, now, now) for feature in FEATURES],
    )


def _call_hook(feature: str, db: Database, message: dict[str, Any]) -> None:
    # 延迟导入，避免功能模块通过 wecom 回到分发器时循环导入。
    if feature == "ai":
        from .ai_runtime import on_new_message
    elif feature == "sku":
        from .sku_flow import on_new_message
    elif feature == "notify":
        from .notify_flow import on_new_message
    elif feature == "join_guide":
        from .join_guide import on_new_message
    elif feature == "new_friend":
        from .new_friend_flow import on_new_message
    else:
        raise ValueError(f"Unknown message dispatch feature: {feature}")
    on_new_message(db, message)


@active_task
def dispatch_one(db: Database, task_id: int) -> bool:
    """在同一事务中刷新消息、调用登记 hook 并完成任务。失败保持 pending。"""
    feature = ""
    try:
        with db.transaction() as connection:
            eligible = connection.execute(_DUE_SQL + " AND d.id = ?", (now_ts(), task_id)).fetchone()
            if eligible is None:
                return False
            task = connection.execute(
                "SELECT message_row_id, feature FROM message_dispatch WHERE id = ?", (task_id,),
            ).fetchone()
            feature = task["feature"]
            current = connection.execute(_REFRESH_SQL, (task["message_row_id"],)).fetchone()
            if current is None:
                raise LookupError("Message conversation is missing")
            message = dict(current)
            connection.execute(
                "UPDATE message_dispatch SET message_json = ?, updated_at = ? WHERE id = ?",
                (_snapshot(message), now_ts(), task_id),
            )
            if message["direction"] == "in" and str(message["message_id"] or "").strip():
                _call_hook(feature, db, message)
            connection.execute(
                "UPDATE message_dispatch SET status = 'done', next_attempt_at = 0, updated_at = ? WHERE id = ?",
                (now_ts(), task_id),
            )
        return True
    except Exception as exc:
        # 上述事务已回滚。错误和退避用独立短事务保存，不阻塞其他功能。
        try:
            with db.transaction() as connection:
                task = connection.execute(
                    "SELECT attempts FROM message_dispatch WHERE id = ? AND status = 'pending'", (task_id,),
                ).fetchone()
                if task is not None:
                    attempts = task["attempts"] + 1
                    now = now_ts()
                    delay = min(300, 2 ** min(attempts, 9))
                    connection.execute(
                        "UPDATE message_dispatch SET attempts = ?, error = ?, next_attempt_at = ?, updated_at = ? "
                        "WHERE id = ? AND status = 'pending'",
                        (attempts, f"{type(exc).__name__}: {exc}"[:2000], now + delay, now, task_id),
                    )
        except Exception as record_error:
            logger.warning("分发错误登记失败 task=%s error_type=%s", task_id, type(record_error).__name__)
        # 异常字符串可能包含客户原话，只把异常类型写入日志。
        logger.warning("消息功能登记失败 task=%s feature=%s error_type=%s", task_id, feature, type(exc).__name__)
        return False


def _process_due(db: Database, limit: int, message_row_id: int | None = None) -> int:
    if limit <= 0:
        return 0
    # 先取得明确的准入布尔值，并触发生效初始化，再查询数据库。
    # active_task 在待机时返回 None，不能把该返回值当作 hook 已成功。
    with active_work() as admitted:
        if not admitted:
            return 0
        completed = 0
        attempted = 0
        while attempted < limit:
            sql = _DUE_SQL
            params: tuple = (now_ts(),)
            if message_row_id is not None:
                sql += " AND d.message_row_id = ?"
                params += (message_row_id,)
            rows = db.query_all(sql + " ORDER BY d.message_row_id, d.id LIMIT ?", params + (limit - attempted,))
            if not rows:
                break
            for row in rows:
                attempted += 1
                if dispatch_one(db, row["id"]):
                    completed += 1
        return completed


def process_once(db: Database, limit: int = 40) -> int:
    """处理最多 limit 项到期登记，返回本次成功完成数。"""
    return _process_due(db, limit)


def process_message(db: Database, rowid: int) -> int:
    """消息提交后加速登记此消息的到期任务，遵守同会话功能 FIFO。"""
    return _process_due(db, len(FEATURES), rowid)


def _run(db: Database) -> None:
    while True:
        try:
            process_once(db)
        except Exception as exc:
            logger.warning("消息分发扫描失败 error_type=%s", type(exc).__name__)
        # process_once 已释放活动门禁及所有数据库事务。
        time.sleep(0.75)


def start(db: Database) -> None:
    """由 main 调用一次；后台持续扫描，待机转生效后独立恢复。"""
    global _worker
    with _worker_lock:
        if _worker is not None:
            return
        worker = threading.Thread(target=_run, args=(db,), daemon=True, name="message-dispatch")
        worker.start()
        _worker = worker


def merge_message_tasks(connection: sqlite3.Connection, source_row_id: int, target_row_id: int) -> None:
    """合并账号删除重复消息前，在调用方事务内迁移任务；done 状态优先。"""
    if source_row_id == target_row_id:
        return
    connection.execute(
        """
        INSERT INTO message_dispatch
            (message_row_id, feature, message_json, status, attempts, next_attempt_at, error, created_at, updated_at)
        SELECT ?, feature, message_json, status, attempts, next_attempt_at, error, created_at, updated_at
        FROM message_dispatch WHERE message_row_id = ?
        ON CONFLICT(message_row_id, feature) DO UPDATE SET
            status = CASE WHEN message_dispatch.status = 'done' OR excluded.status = 'done'
                          THEN 'done' ELSE 'pending' END,
            attempts = MAX(message_dispatch.attempts, excluded.attempts),
            next_attempt_at = CASE WHEN message_dispatch.status = 'done' OR excluded.status = 'done'
                                   THEN 0 ELSE MAX(message_dispatch.next_attempt_at, excluded.next_attempt_at) END,
            error = CASE WHEN excluded.error != '' AND
                              (message_dispatch.error = '' OR excluded.updated_at >= message_dispatch.updated_at)
                         THEN excluded.error ELSE message_dispatch.error END,
            created_at = MIN(message_dispatch.created_at, excluded.created_at),
            updated_at = MAX(message_dispatch.updated_at, excluded.updated_at)
        """,
        (target_row_id, source_row_id),
    )
    connection.execute("DELETE FROM message_dispatch WHERE message_row_id = ?", (source_row_id,))
