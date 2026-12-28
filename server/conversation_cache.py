"""工作台列表缓存：同一读快照内识别变化，只读取变化会话的消息元数据。"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
import hashlib
import json
import threading
from typing import Callable

REVISION_TABLE = "workbench_conversation_revisions"
QUERY_BATCH_SIZE = 400
_VIEW_FIELDS = (
    "conversation_id", "account_id", "wecom_conversation_id", "display_name", "conversation_type",
    "last_message", "last_message_at", "last_read_at", "suggestion_status", "suggestion",
    "suggestion_action", "suggestion_images", "suggestion_message_id", "message_version",
)
_MESSAGE_FIELDS = (
    "id", "conversation_id", "account_id", "direction", "sender_id", "sender_name", "send_time", "received_at",
)
_BINDING_FIELDS = ("record_id", "cid", "account_id", "source_message_id")
_cache_guard = threading.Lock()


def _has_private_history(view: dict) -> bool:
    # 与 private_history_map 的 SQL 范围一致，空类型会话不额外推断客户身份。
    return view["conversation_type"] == "private" or (
        view["conversation_type"] == "customer_service" and view["wecom_conversation_id"].startswith("S:"))


@dataclass(frozen=True)
class CachedJSON:
    body: bytes
    etag: str


def encode_json(value) -> CachedJSON:
    body = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return CachedJSON(body, '"' + hashlib.sha256(body).hexdigest() + '"')


def install_revision_triggers(connection) -> None:
    """新增列迁移完成后安装；旧槽位的正常 SQL 写入也会更新共享修订号。"""
    def bump(reference: str, key: str, messages: bool, *, when: str = "") -> str:
        message_revision = 1 if messages else 0
        return (
            f"INSERT INTO {REVISION_TABLE}(conversation_id,view_revision,message_revision) "
            f"SELECT {reference}.{key},1,{message_revision} WHERE {reference}.{key} IS NOT NULL "
            + (f"AND ({when}) " if when else "")
            + "ON CONFLICT(conversation_id) DO UPDATE SET "
            f"view_revision=view_revision+1,message_revision=message_revision+{message_revision};"
        )

    statements = []
    for name, table, key, columns, messages in (
        ("messages", "messages", "conversation_id", _MESSAGE_FIELDS, True),
        ("conversations", "conversations", "conversation_id", _VIEW_FIELDS, False),
        ("suggestion_binding", "ai_reply_records", "cid", _BINDING_FIELDS, False),
    ):
        for operation, reference in (("INSERT", "NEW"), ("DELETE", "OLD")):
            statements.append(
                f"CREATE TRIGGER IF NOT EXISTS workbench_cache_{name}_{operation.lower()} "
                f"AFTER {operation} ON {table} BEGIN {bump(reference, key, messages)} END;"
            )
        changed = " OR ".join(f"OLD.{column} IS NOT NEW.{column}" for column in columns)
        statements.append(
            f"CREATE TRIGGER IF NOT EXISTS workbench_cache_{name}_update "
            f"AFTER UPDATE OF {','.join(columns)} ON {table} WHEN {changed} BEGIN "
            + bump("OLD", key, messages)
            + bump("NEW", key, messages, when=f"NEW.{key} IS NOT OLD.{key}")
            + " END;"
        )
    connection.executescript("\n".join(statements))


@dataclass
class MessageFacts:
    revision: object
    private: bool
    wecom_id: str
    read_boundary: int = 0
    last_direction: str = ""
    receipts: dict = field(default_factory=dict)
    history: list = field(default_factory=list)

    def discard_read(self, boundary: int) -> None:
        if boundary <= self.read_boundary:
            return
        remaining = {}
        for sender, times in self.receipts.items():
            offset = bisect_right(times, boundary)
            if offset < len(times):
                remaining[sender] = times[offset:]
        self.receipts = remaining
        self.read_boundary = boundary

    def unread_count(self, last_read_at, internal_ids: frozenset) -> int:
        boundary = last_read_at or 0
        return sum(len(times) - bisect_right(times, boundary)
                   for sender, times in self.receipts.items() if sender not in internal_ids)


@dataclass
class _AccountView:
    signature: tuple
    account_signature: tuple
    internal_ids: frozenset
    rows: dict
    facts: dict
    items_by_id: dict
    items: list
    serial: int


class ConversationCache:
    def __init__(self, db):
        self.db = db
        # 锁只用于工作台列表缓存，人工发送和后台写库不取此锁。
        # 等待中的标签页在取得锁后读最新快照，复用已完成的在途计算。
        self.lock = threading.Lock()
        self.accounts: dict[int, _AccountView] = {}
        self.responses: dict[str, tuple[tuple, CachedJSON]] = {}
        self.schema_version = None
        self.account_columns: set[str] = set()
        self.has_revisions = False
        self.has_ai_records = False
        self.serial = 0

    def _schema(self, connection) -> None:
        version = connection.execute("PRAGMA schema_version").fetchone()[0]
        if version == self.schema_version:
            return
        self.account_columns = {row["name"] for row in connection.execute("PRAGMA table_info(accounts)")}
        tables = {row["name"] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN (?,?)",
            (REVISION_TABLE, "ai_reply_records"))}
        self.has_revisions = REVISION_TABLE in tables
        self.has_ai_records = "ai_reply_records" in tables
        self.schema_version = version

    def _view_query(self) -> str:
        fields = ",".join(f"c.{name}" for name in _VIEW_FIELDS)
        if self.has_ai_records:
            return (
                f"SELECT {fields},r.record_id AS suggestion_record_id FROM conversations c "
                "LEFT JOIN ai_reply_records r ON r.cid=c.conversation_id "
                "AND r.account_id=c.account_id AND r.source_message_id=c.suggestion_message_id "
            )
        return f"SELECT {fields},NULL AS suggestion_record_id FROM conversations c "

    def _headers(self, connection, account_id: int) -> tuple[list, dict]:
        if self.has_revisions:
            rows = connection.execute(
                "SELECT c.conversation_id,COALESCE(r.view_revision,0) AS view_revision,"
                "COALESCE(r.message_revision,0) AS message_revision FROM conversations c "
                f"LEFT JOIN {REVISION_TABLE} r ON r.conversation_id=c.conversation_id "
                "WHERE c.account_id=? ORDER BY c.last_message_at DESC,c.conversation_id",
                (str(account_id),)).fetchall()
            return [(row["conversation_id"], row["view_revision"], row["message_revision"]) for row in rows], {}
        # 新版待机、尚未初始化修订表时仍可只读旧库；现有消息版本与完整显示字段作签名。
        rows = {row["conversation_id"]: dict(row) for row in connection.execute(
            self._view_query() + "WHERE c.account_id=? ORDER BY c.last_message_at DESC,c.conversation_id",
            (str(account_id),))}
        return [(cid, tuple(row.values()), row["message_version"] or 0) for cid, row in rows.items()], rows

    def _load_views(self, connection, account_id: int, ids: list[str], *, all_ids: bool) -> dict:
        if not ids:
            return {}
        query = self._view_query() + "WHERE c.account_id=?"
        if all_ids:
            return {row["conversation_id"]: dict(row) for row in connection.execute(query, (str(account_id),))}
        result = {}
        for offset in range(0, len(ids), QUERY_BATCH_SIZE):
            batch = ids[offset:offset + QUERY_BATCH_SIZE]
            sql = query + " AND c.conversation_id IN (" + ",".join("?" for _ in batch) + ")"
            result.update((row["conversation_id"], dict(row))
                          for row in connection.execute(sql, (str(account_id), *batch)))
        return result

    def _load_facts(self, connection, account_id: int, revisions: dict, views: dict, *, all_ids: bool) -> dict:
        """批量读窄字段，一次完成最后方向、未读时间索引及私聊昵称证据。"""
        if not revisions:
            return {}
        result = {
            cid: MessageFacts(revision, _has_private_history(views[cid]), views[cid]["wecom_conversation_id"],
                              read_boundary=views[cid]["last_read_at"] or 0)
            for cid, revision in revisions.items()
        }
        latest_ids = {cid: -1 for cid in result}
        histories = {cid: {} for cid, facts in result.items() if facts.private}
        ids = list(revisions)
        batches = [None] if all_ids else [ids[offset:offset + QUERY_BATCH_SIZE]
                                        for offset in range(0, len(ids), QUERY_BATCH_SIZE)]
        for batch in batches:
            query = (
                "SELECT id,conversation_id,direction,sender_id,sender_name,send_time,received_at "
                "FROM messages WHERE account_id=?"
            )
            params = (str(account_id),)
            if batch is not None:
                query += " AND conversation_id IN (" + ",".join("?" for _ in batch) + ")"
                params += tuple(batch)
            for row in connection.execute(query, params):
                cid = row["conversation_id"]
                facts = result.get(cid)
                if facts is None:
                    continue
                if row["direction"] in ("in", "out") and row["id"] > latest_ids[cid]:
                    latest_ids[cid], facts.last_direction = row["id"], row["direction"]
                if row["direction"] != "in":
                    continue
                if row["received_at"] > facts.read_boundary:
                    facts.receipts.setdefault(row["sender_id"], []).append(row["received_at"])
                if not facts.private:
                    continue
                key = (row["sender_id"], row["sender_name"])
                timestamp = row["send_time"] or row["received_at"] or 0
                previous = histories[cid].get(key)
                if previous is None:
                    histories[cid][key] = {
                        "conversation_id": cid, "id": row["id"], "sender_id": row["sender_id"],
                        "sender_name": row["sender_name"], "message_time": timestamp,
                        "wecom_conversation_id": facts.wecom_id, "name_id": row["id"],
                    }
                else:
                    previous["id"] = max(previous["id"], row["id"])
                    if (timestamp, row["id"]) > (previous["message_time"], previous["name_id"]):
                        previous["message_time"], previous["name_id"] = timestamp, row["id"]
        for cid, facts in result.items():
            facts.receipts = {sender: tuple(sorted(times)) for sender, times in facts.receipts.items()}
            if facts.private:
                facts.history = sorted(histories[cid].values(),
                                       key=lambda row: (row["message_time"], row["name_id"]), reverse=True)
        return result

    def _account_items(self, connection, account: dict, internal_ids: frozenset, make_item: Callable) -> _AccountView:
        account_id = account["id"]
        headers, fallback_views = self._headers(connection, account_id)
        signature = (self.has_revisions, self.has_ai_records, tuple(headers))
        account_signature = tuple(account.values())
        previous = self.accounts.get(account_id)
        if (previous is not None and previous.signature == signature
                and previous.account_signature == account_signature and previous.internal_ids == internal_ids):
            return previous
        reuse = previous is not None and previous.signature[:2] == signature[:2]
        previous_headers = {cid: (view, messages) for cid, view, messages in previous.signature[2]} if reuse else {}
        ids = [cid for cid, _, _ in headers]
        dirty_views = [cid for cid, view, _ in headers
                       if cid not in previous_headers or previous_headers[cid][0] != view]
        views = {cid: previous.rows[cid] for cid in ids if reuse and cid in previous.rows}
        views.update(fallback_views or self._load_views(
            connection, account_id, dirty_views, all_ids=len(dirty_views) == len(ids)))
        facts = {cid: previous.facts[cid] for cid in ids if reuse and cid in previous.facts}
        dirty_facts = {}
        for cid, _, revision in headers:
            current = facts.get(cid)
            private = _has_private_history(views[cid])
            boundary = views[cid]["last_read_at"] or 0
            if (current is None or current.revision != revision or current.private != private
                    or current.wecom_id != views[cid]["wecom_conversation_id"] or boundary < current.read_boundary):
                dirty_facts[cid] = revision
            else:
                # 已读只推进边界并释放旧时间戳；历史导入等操作回退边界时重新读取该会话。
                current.discard_read(boundary)
        facts.update(self._load_facts(connection, account_id, dirty_facts, views,
                                      all_ids=len(dirty_facts) == len(ids)))
        dirty_items = set(dirty_views) | dirty_facts.keys()
        render_all = (not reuse or previous.account_signature != account_signature or previous.internal_ids != internal_ids)
        items_by_id = {
            cid: make_item(views[cid], account, facts[cid], internal_ids)
            if render_all or cid in dirty_items else previous.items_by_id[cid]
            for cid in ids
        }
        self.serial += 1
        result = _AccountView(signature, account_signature, internal_ids, views, facts, items_by_id,
                              [items_by_id[cid] for cid in ids], self.serial)
        self.accounts[account_id] = result
        return result

    def conversations(self, slug: str, make_item: Callable) -> CachedJSON | None:
        with self.lock:
            with self.db.connection() as connection:
                # BEGIN 为只读快照，不取 BEGIN IMMEDIATE 的写锁。
                connection.execute("BEGIN")
                self._schema(connection)
                workspace = connection.execute("SELECT id FROM workspaces WHERE slug=?", (slug,)).fetchone()
                if workspace is None:
                    self.responses.pop(slug, None)
                    return None
                hidden = "hide_group_unread" if "hide_group_unread" in self.account_columns else "NULL"
                all_accounts = [dict(row) for row in connection.execute(
                    f"SELECT id,username,corp_name,logged_in,user_id,{hidden} AS hide_group_unread FROM accounts ORDER BY id")]
                internal_ids = frozenset(row["user_id"] for row in all_accounts if row["user_id"] not in (None, ""))
                member_ids = {row["account_id"] for row in connection.execute(
                    "SELECT account_id FROM workspace_accounts WHERE workspace_id=?", (workspace["id"],))}
                views = [(account["id"], self._account_items(connection, account, internal_ids, make_item))
                         for account in all_accounts if account["id"] in member_ids]
                response_key = (workspace["id"], tuple((account_id, view.serial) for account_id, view in views))
                cached = self.responses.get(slug)
                if cached is not None and cached[0] == response_key:
                    return cached[1]
                response = encode_json({"conversations": [item for _, view in views for item in view.items]})
                self.responses[slug] = (response_key, response)
                existing_ids = {account["id"] for account in all_accounts}
                self.accounts = {account_id: view for account_id, view in self.accounts.items() if account_id in existing_ids}
                return response


def cache_for(db) -> ConversationCache:
    with _cache_guard:
        cache = getattr(db, "_workbench_conversation_cache", None)
        if cache is None:
            cache = ConversationCache(db)
            db._workbench_conversation_cache = cache
        return cache
