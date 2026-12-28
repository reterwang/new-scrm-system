"""SQLite 连接管理。

普通操作使用短连接，功能登记事务内复用同一连接。
事务的提交、回滚和提交后回调由上下文管理器统一管理。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path


def now_ts() -> int:
    return int(time.time())


class Database:
    def __init__(self, path: Path):
        self.path = path
        self._local = threading.local()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    @contextmanager
    def connection(self):
        shared = getattr(self._local, "connection", None)
        if shared is not None:
            try:
                yield shared
            except BaseException:
                self._local.rollback_only = True
                raise
            return
        connection = self.connect()
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def transaction(self):
        """复用本线程的登记事务，最外层提交后再启动异步工作。"""
        if getattr(self._local, "connection", None) is not None:
            with self.connection() as connection:
                yield connection
            return
        callbacks = []
        with self.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._local.connection = connection
            self._local.callbacks = callbacks
            self._local.rollback_only = False
            try:
                yield connection
                if self._local.rollback_only:
                    raise RuntimeError("登记事务的内部操作失败，整次登记已回滚")
            finally:
                del self._local.connection
                del self._local.callbacks
                del self._local.rollback_only
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logging.getLogger("qimu.db").exception("已提交任务的后台启动失败，将由持久状态恢复")

    def after_commit(self, callback):
        callbacks = getattr(self._local, "callbacks", None)
        if callbacks is None:
            callback()
        else:
            callbacks.append(callback)

    def initialize(self, schema_path: Path) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 第一步把旧库升级成「会话和消息按账号区分」的结构。全新的库（还没有任何表）和
        # 已经升级过的库不做任何事。必须排在 schema 前面：schema 里的索引用到了新加的列
        migrate_account_scope(self)
        migrate_ai_usage_report_accounts(self)
        # 第二步按 schema 建表：全新的库在这里建出全部的表，已有的库不会因为建表语句变化而改动
        with self.connection() as connection:
            connection.executescript(schema_path.read_text(encoding="utf-8"))
        with self.connection() as connection:
            # 已有的表不会因为建表语句变化而自动加列，这里补上后来新增的列
            for table, column, definition in NEW_COLUMNS:
                columns = [row["name"] for row in connection.execute(f"PRAGMA table_info({table})")]
                if column not in columns:
                    connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                    if table == "accounts" and column == "last_message_received_at":
                        connection.execute(
                            "UPDATE accounts SET last_message_received_at = "
                            "(SELECT MAX(received_at) FROM messages WHERE account_id = CAST(accounts.id AS TEXT) "
                            "AND event_type IN (11041,11042,11043,11044,11045))")
            # 白名单从「每个分组一份」改成了所有分组共用的名单，旧的按分组存储的表不再使用
            connection.execute("DROP TABLE IF EXISTS whitelists")
        # 修订触发器引用消息版本和建议字段，必须等旧库的新增列补齐并提交后安装。
        from .conversation_cache import install_revision_triggers
        with self.connection() as connection:
            install_revision_triggers(connection)
            # mentions 是后加的列，相关索引须在旧库补齐列之后创建。
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_messages_conversation_mentions ON messages (conversation_id) "
                "WHERE mentions IS NOT NULL AND mentions NOT IN ('', '[]')")


    def query_all(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self.connection() as connection:
            return connection.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self.connection() as connection:
            return connection.execute(sql, params).fetchone()

    def execute(self, sql: str, params: tuple = ()) -> int:
        with self.connection() as connection:
            cursor = connection.execute(sql, params)
            return cursor.lastrowid or cursor.rowcount


# 数据库第一次建成之后新增的列：(表, 列, 类型)
NEW_COLUMNS = [
    ("workspaces", "settings", "TEXT"),
    ("accounts", "http_port", "INTEGER"),
    ("accounts", "hide_group_unread", "INTEGER"),
    ("accounts", "avatar_alias", "TEXT"),
    ("accounts", "login_status_override", "INTEGER"),
    ("accounts", "login_status_marked_at", "INTEGER"),
    ("accounts", "last_message_received_at", "INTEGER"),
    ("messages", "image_file", "TEXT"),
    ("messages", "audio_file", "TEXT"),
    ("messages", "video_file", "TEXT"),
    ("messages", "mentions", "TEXT"),
    ("conversations", "suggestion_status", "TEXT"),
    ("conversations", "suggestion", "TEXT"),
    ("conversations", "suggestion_action", "TEXT"),
    ("conversations", "suggestion_images", "TEXT"),
    ("conversations", "suggestion_message_id", "TEXT"),
    ("conversations", "last_read_at", "INTEGER"),
    # 消息群提醒的批次记下登记时要发到哪里，等待期间换了目标就不再发送
    ("notify_batches", "asset_id", "INTEGER NOT NULL DEFAULT 0"),
    ("notify_batches", "chat_id", "TEXT NOT NULL DEFAULT ''"),
    # 会话的消息每变化一次（新消息、图片下载完成）加一。工作台据此判断要不要重新读取消息
    ("conversations", "message_version", "INTEGER NOT NULL DEFAULT 0"),
    # 白名单选用的飞书表资产
    ("whitelist_items", "table_asset_id", "INTEGER NOT NULL DEFAULT 0"),
    # 每次领取生成独立标识，切换后丢弃旧模型请求的迟到结果
    ("sku_batches", "claim_token", "TEXT NOT NULL DEFAULT ''"),
    ("join_guide_sends", "payload", "TEXT NOT NULL DEFAULT ''"),
    ("join_guide_sends", "state", "TEXT NOT NULL DEFAULT 'legacy'"),
    ("join_guide_sends", "error", "TEXT NOT NULL DEFAULT ''"),
    ("ai_reply_operations", "workspace_id", "INTEGER NOT NULL DEFAULT 0"),
    ("ai_reply_operations", "ai_available_at_send", "INTEGER NOT NULL DEFAULT 0"),
    ("ai_reply_operations", "ai_record_id", "TEXT NOT NULL DEFAULT ''"),
    ("ai_reply_operations", "adoption_status", "TEXT NOT NULL DEFAULT ''"),
]


# 按账号区分的结构里，messages 表最后追加的列。换表时按它核对旧表的列，缺的先补上
MESSAGE_TABLE_NAME = "messages"


def migrate_account_scope(db: Database) -> None:
    """把旧库升级成「会话和消息按账号区分」的结构。新库或已经升级过的库不做任何事。

    旧库里会话的 conversation_id 就是企微的真实会话 ID，消息按 message_id 全库唯一。
    两个客服在同一个群里时会用到同一个会话 ID、收到同一条消息，所以改成：

    - conversations 增加 wecom_conversation_id 列，真实 ID 复制进去；原有的 conversation_id
      保持不变，继续作为内部标识，消息、批次、发送记录都不用改。
    - messages 的去重改成「账号 + message_id」。SQLite 不能直接修改唯一约束，所以换一张新表，
      行的 id、全部字段和自增序号都原样带过去。

    整个迁移（包括最后的外键检查）在一个事务里，任何一步出错都回滚到原来的样子。
    可以重复启动：已经升级过的库（conversations 里有 wecom_conversation_id 列）直接跳过。
    """
    connection = db.connect()
    try:
        conversation_columns = [row["name"] for row in connection.execute("PRAGMA table_info(conversations)")]
        # 还没有任何表，是全新的库（schema 已经建好按账号区分的结构）
        if not conversation_columns or "wecom_conversation_id" in conversation_columns:
            return

        # 换表要删除旧表，期间要关掉外键检查。foreign_key_check 是独立的命令，关着开关也能运行，
        # 所以在提交之前检查：有问题就回滚，库里保持原来的样子
        foreign_keys_on = connection.execute("PRAGMA foreign_keys").fetchone()[0]
        if foreign_keys_on:
            connection.execute("PRAGMA foreign_keys = OFF")
        connection.isolation_level = None
        try:
            connection.execute("BEGIN IMMEDIATE")
            # 再确认一次：两个进程同时启动时，另一个可能已经升级完
            columns = [row["name"] for row in connection.execute("PRAGMA table_info(conversations)")]
            if "wecom_conversation_id" in columns:
                connection.execute("ROLLBACK")
                return
            connection.execute(
                "ALTER TABLE conversations ADD COLUMN wecom_conversation_id TEXT NOT NULL DEFAULT ''")
            # 旧库里会话的 conversation_id 就是企微的真实会话 ID，原样复制过去
            connection.execute("UPDATE conversations SET wecom_conversation_id = conversation_id")
            # 消息表按 (conversation_id, account_id) 关联会话，SQLite 要求这两列上有唯一索引。
            # conversation_id 本身是主键，这一条不改变数据含义。另一个按账号区分的唯一索引由 schema 建
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_conversations_id_account "
                "ON conversations (conversation_id, account_id)")

            # 先读出旧 messages 表的列定义，再改名。改名后索引跟着旧表走了，名字要腾出来给新表
            message_columns = [dict(row) for row in connection.execute("PRAGMA table_info(messages)")]
            sequence = connection.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = ?", (MESSAGE_TABLE_NAME,)).fetchone()
            connection.execute("ALTER TABLE messages RENAME TO messages_old")
            for index in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'messages_old' "
                    "AND name NOT LIKE 'sqlite_autoindex%'").fetchall():
                connection.execute(f"DROP INDEX {index['name']}")
            column_sql = ", ".join(column_definition(row) for row in message_columns)
            connection.execute(
                "CREATE TABLE messages (" + column_sql + ", "
                "FOREIGN KEY (conversation_id, account_id) REFERENCES conversations (conversation_id, account_id), "
                "UNIQUE (account_id, message_id))")
            names = ", ".join(row["name"] for row in message_columns)
            connection.execute(f"INSERT INTO messages ({names}) SELECT {names} FROM messages_old")
            # 自增序号在删掉旧表之前读出来；新表接着原来的序号往下，旧消息的行号不会被新消息复用
            high_water = max(int(sequence["seq"]) if sequence else 0, int(
                connection.execute("SELECT MAX(id) FROM messages_old").fetchone()[0] or 0))
            connection.execute("DROP TABLE messages_old")
            current = connection.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = ?", (MESSAGE_TABLE_NAME,)).fetchone()
            if current is None:
                connection.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
                                   (MESSAGE_TABLE_NAME, high_water))
            elif int(current["seq"]) < high_water:
                connection.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = ?",
                                   (high_water, MESSAGE_TABLE_NAME))
            # 提交之前检查外键。旧库的消息只按会话关联，没有约束账号一致；有不一致的行时整次迁移回滚
            problems = connection.execute("PRAGMA foreign_key_check").fetchall()
            if problems:
                raise RuntimeError(f"旧库里有 {len(problems)} 处消息和会话的账号不一致，无法自动升级")
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.isolation_level = ""
            if foreign_keys_on:
                connection.execute("PRAGMA foreign_keys = ON")
    finally:
        connection.close()


def migrate_ai_usage_report_accounts(db: Database) -> None:
    """日报从按分组改为按账号，保留旧记录并撤销旧版尚未发送的合计日报。"""
    with db.transaction() as connection:
        columns = connection.execute("PRAGMA table_info(ai_usage_report_outbox)").fetchall()
        if not columns or any(row["name"] == "account_id" for row in columns):
            return
        sequence = connection.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='ai_usage_report_outbox'").fetchone()
        definitions = ", ".join(column_definition(row) for row in columns)
        connection.execute(
            "CREATE TABLE ai_usage_report_outbox_new (" + definitions + ", "
            "account_id INTEGER NOT NULL DEFAULT 0, account_name TEXT NOT NULL DEFAULT '', "
            "report_kind TEXT NOT NULL DEFAULT 'daily', range_start REAL NOT NULL DEFAULT 0, "
            "range_end REAL NOT NULL DEFAULT 0, UNIQUE(request_id))")
        names = ", ".join(quote_identifier(row["name"]) for row in columns)
        connection.execute(
            f"INSERT INTO ai_usage_report_outbox_new ({names},report_kind) "
            f"SELECT {names},'legacy' FROM ai_usage_report_outbox")
        connection.execute(
            "UPDATE ai_usage_report_outbox_new SET status='cancelled',error='已改为按账号推送，取消旧分组合计日报' "
            "WHERE status IN ('pending','sending')")
        connection.execute("DROP TABLE ai_usage_report_outbox")
        connection.execute("ALTER TABLE ai_usage_report_outbox_new RENAME TO ai_usage_report_outbox")
        if sequence:
            connection.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='ai_usage_report_outbox'",
                               (sequence["seq"],))


def column_definition(row) -> str:
    """把 PRAGMA table_info 的一行还原成建表用的列定义。"""
    definition = f"{quote_identifier(row['name'])} {row['type']}"
    if row["notnull"]:
        definition += " NOT NULL"
    if row["dflt_value"] is not None:
        definition += f" DEFAULT {row['dflt_value']}"
    if row["pk"]:
        definition += " PRIMARY KEY AUTOINCREMENT"
    return definition


def quote_identifier(name: str) -> str:
    """列名或表名放进 SQL 时用双引号包起来。"""
    return '"' + name.replace('"', '""') + '"'
