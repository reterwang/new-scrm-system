"""新好友私聊流程：持久登记、15 秒合批、独立模型工作和逐步外发检查点。"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import threading
import time
import uuid

from . import new_friend_notify, new_friend_sync as table_sync
from .conversation_identity import canonical_conversation_type, ensure_conversation, peer_of, valid_peer_name
from .db import Database
from .new_friend_playbook import (
    BRANCHES, DEFAULTS, DEMAND_FIELDS, branch_action, classify_result, normalize_classification, reply_text,
)
from .runtime_paths import active_task, active_work, backend_is_active

logger = logging.getLogger("qimu.new_friend")
QUIET_SECONDS = 15
LEASE_SECONDS = 600
MAX_MODEL_ATTEMPTS = 3
GROUP_RETRY_SECONDS = 60
DEFAULT_MODEL = "deepseek-v4-flash"
IMAGE_PLACEHOLDER = "[客户发送了图片，当前对话流程未读取图片内容]"
ACTIVE = ("pending_open", "awaiting_reply", "awaiting_d2", "delivering")
NOTICE = re.compile(r"^(?:\[系统提示\]\s*)?(?:你已添加了[^\r\n]{1,180}[，,]\s*现在可以开始聊天了[。.!！]?|我通过了你的联系人验证请求[，,]\s*现在我们可以开始聊天了[。.!！]?)$")
SCHEMA = """
CREATE TABLE IF NOT EXISTS new_friend_sessions (
    session_key TEXT PRIMARY KEY,
    workspace_id INTEGER NOT NULL,
    conversation_id TEXT NOT NULL,
    wecom_conversation_id TEXT NOT NULL,
    account_id INTEGER NOT NULL,
    self_user_id TEXT NOT NULL,
    peer_id TEXT NOT NULL,
    client_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'initial',
    revision INTEGER NOT NULL DEFAULT 0,
    plan_revision INTEGER,
    state_json TEXT NOT NULL,
    config_json TEXT NOT NULL,
    ready_at REAL NOT NULL,
    due_at REAL,
    owner TEXT,
    lease_until REAL,
    model_attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_new_friend_ready ON new_friend_sessions(status,ready_at,due_at);
CREATE INDEX IF NOT EXISTS idx_new_friend_workspace ON new_friend_sessions(workspace_id,created_at);
CREATE TABLE IF NOT EXISTS new_friend_inputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL,
    message_id TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    UNIQUE(session_key,message_id),
    FOREIGN KEY(session_key) REFERENCES new_friend_sessions(session_key)
);
CREATE TABLE IF NOT EXISTS new_friend_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    request_json TEXT,
    result_json TEXT,
    created_at REAL NOT NULL,
    sent_at REAL,
    error TEXT,
    FOREIGN KEY(session_key) REFERENCES new_friend_sessions(session_key)
);
CREATE INDEX IF NOT EXISTS idx_new_friend_send ON new_friend_sends(session_key,status,id);
"""

SETTING_KEYS = (
    "settingNewFriend", "newFriendAsset", "newFriendMembers", "newFriendGroupGreeting",
    "newFriendTableId", "newFriendTableUrl", "newFriendTableBot",
)


def is_add_notice(content: object) -> bool:
    return isinstance(content, str) and bool(NOTICE.fullmatch(content.strip()))


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _key(account_id: int, peer_id: str) -> str:
    return hashlib.sha256(_json([str(account_id), peer_id]).encode("utf-8")).hexdigest()


def _settings(raw: str | None) -> dict:
    value = json.loads(raw or "{}")
    return value if isinstance(value, dict) else {}


def _group_greeting(settings: dict) -> str:
    from .settings import DEFAULT_NEW_FRIEND_GROUP_GREETING, NEW_FRIEND_GROUP_GREETING_MAX_LENGTH
    from .new_friend_groups import GroupNotReady

    text = settings.get("newFriendGroupGreeting", DEFAULT_NEW_FRIEND_GROUP_GREETING)
    if not isinstance(text, str) or not text.strip():
        raise GroupNotReady("group_greeting_missing", "请先在分组设置填写入群招呼语")
    if len(text) > NEW_FRIEND_GROUP_GREETING_MAX_LENGTH:
        raise GroupNotReady("group_greeting_invalid", "入群招呼语最多4000字，请在分组设置修改")
    return text


def _account(connection, account_id: int) -> tuple[dict | None, dict]:
    row = connection.execute(
        "SELECT a.*,wa.workspace_id,w.settings AS workspace_settings FROM accounts a "
        "LEFT JOIN workspace_accounts wa ON wa.account_id=a.id "
        "LEFT JOIN workspaces w ON w.id=wa.workspace_id WHERE a.id=?", (int(account_id),)).fetchone()
    return (dict(row), _settings(row["workspace_settings"])) if row else (None, {})


def _admit(connection, row: dict) -> tuple[str, dict | None]:
    """每一步重新取账号当前位置，并核对原分组、开关和稳定身份。"""
    account, settings = _account(connection, row["account_id"])
    conversation = connection.execute(
        "SELECT * FROM conversations WHERE conversation_id=? AND account_id=?",
        (row["conversation_id"], str(row["account_id"]))).fetchone()
    if (not account or account["workspace_id"] != row["workspace_id"] or not settings.get("settingNewFriend")
            or account["user_id"] != row["self_user_id"] or not conversation
            or conversation["wecom_conversation_id"] != row["wecom_conversation_id"]
            or canonical_conversation_type(conversation["conversation_type"], row["wecom_conversation_id"]) != "private"
            or peer_of(row["wecom_conversation_id"], account["user_id"]) != row["peer_id"]):
        return "cancel", account
    if not account["logged_in"] or not account["node_ip"] or int(account["client_id"] or 0) <= 0:
        return "wait", account
    return "allow", account


def _cancel(connection, row: dict, now: float, reason: str) -> None:
    connection.execute(
        "UPDATE new_friend_sessions SET status='cancelled',error=?,due_at=NULL,owner=NULL,"
        "lease_until=NULL,updated_at=? WHERE session_key=? AND created_at=?",
        (reason, now, row["session_key"], row["created_at"]))
    connection.execute(
        "UPDATE new_friend_sends SET status='cancelled',error=? WHERE session_key=? AND status='pending'",
        (reason, row["session_key"]))
    # 流程停止不撤销客户建联同步；同步 worker 自行处理开关暂停及绑定变化。


def on_system_event(db: Database, event: dict, account_id: int) -> bool:
    """只消费私聊 type=11041 的完整添加通知；群聊同形文字继续普通消息管线。"""
    data = event.get("data")
    if str(event.get("type", event.get("event_type"))) != "11041" or not isinstance(data, dict):
        return False
    actual = str(data.get("conversation_id") or data.get("room_conversation_id") or "").strip()
    if (not actual.startswith("S:")
            or canonical_conversation_type(data.get("conversation_type"), actual) != "private"
            or not is_add_notice(data.get("content") or data.get("text_content"))):
        return False
    with active_work() as admitted:
        if not admitted:
            return True
        with db.transaction() as connection:
            account, settings = _account(connection, account_id)
            if not account or not account["workspace_id"] or not settings.get("settingNewFriend"):
                return True
            own = str(account["user_id"] or "").strip()
            peer = peer_of(actual, own)
            if not own or not peer or own == peer or actual not in (f"S:{own}_{peer}", f"S:{peer}_{own}"):
                return True
            reported = str(data.get("account_wxid") or "").strip()
            if reported and reported != own:
                return True
            # 添加通知的 sender/receiver 可能是系统标识，不用于判断私聊双方或通知方向。
            sender = str(data.get("sender") or "").strip()
            if event.get("client") is not None and str(event["client"]) != str(account["client_id"]):
                return True
            key = _key(int(account_id), peer)
            if connection.execute("SELECT 1 FROM new_friend_sessions WHERE session_key=?", (key,)).fetchone():
                return True
            content = str(data.get("content") or data.get("text_content") or "").strip()
            added_name = re.search(r"你已添加了([^\r\n]+?)[，,]\s*现在可以开始聊天了", content)
            supplied_name = (data.get("sender_name") or data.get("sender_nick") or "") if sender == peer else ""
            name = valid_peer_name(supplied_name, peer, own, account["username"], actual)
            if not name and added_name:
                name = valid_peer_name(added_name[1], peer, own, account["username"], actual)
            now = time.time()
            conversation = ensure_conversation(
                connection, int(account_id), actual, client_id=account["client_id"], conversation_type="private",
                display_name=name or peer, created_at=int(now), updated_at=int(now))
            state = {"history": [], "first_message": "", "refusal_count": 0, "group_action_version": 1,
                     "customer_name": name, "demand": {field: "" for field in DEMAND_FIELDS}}
            config = {key: copy.deepcopy(settings.get(key)) for key in SETTING_KEYS}
            config.update(account_name=account["username"] or "", account_user_id=own, customer_name=name)
            connection.execute(
                "INSERT INTO new_friend_sessions (session_key,workspace_id,conversation_id,wecom_conversation_id,"
                "account_id,self_user_id,peer_id,client_id,status,state_json,config_json,ready_at,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,'pending_open',?,?,?,?,?)",
                (key, int(account["workspace_id"]), conversation["conversation_id"], actual, int(account_id), own,
                 peer, int(account["client_id"]), _json(state), _json(config), now + QUIET_SECONDS, now, now))
            session = dict(connection.execute("SELECT * FROM new_friend_sessions WHERE session_key=?", (key,)).fetchone())
            table_sync.enqueue_contact(connection, session, now)
    return True


@active_task
def on_new_message(db: Database, message: dict) -> None:
    """分发器事务内登记客户入站文字/图片，不从旧会话或普通消息启动流程。"""
    from .wecom import message_media_kind
    if (message.get("direction") != "in" or not message.get("message_id")
            or not message.get("wecom_conversation_id")):
        return
    kind = message.get("message_type")
    media_kind = message_media_kind(message.get("content_type"), message.get("event_type"))
    if media_kind in ("voice", "video"):
        return
    if media_kind == "image" or kind == "image":
        content = IMAGE_PLACEHOLDER
    elif kind in ("text", "rich_text") or (not kind and str(message.get("event_type")) == "11041"):
        # 原始 11041 文本可没有 message_type；extract_message 会保留为空字符串。
        raw_content = message.get("content")
        content = raw_content.strip() if isinstance(raw_content, str) else ""
    else:
        return
    if not content:
        return
    with db.transaction() as connection:
        row = connection.execute(
            "SELECT * FROM new_friend_sessions WHERE account_id=? AND conversation_id=? AND wecom_conversation_id=?",
            (int(message["account_id"]), message["conversation_id"], message["wecom_conversation_id"])).fetchone()
        if not row or row["status"] not in ACTIVE or message.get("sender_id") != row["peer_id"]:
            return
        row = dict(row)
        decision, _ = _admit(connection, row)
        now = time.time()
        if decision == "cancel":
            _cancel(connection, row, now, "disabled_or_scope_changed")
            return
        inserted = connection.execute(
            "INSERT OR IGNORE INTO new_friend_inputs(session_key,message_id,content,created_at) VALUES (?,?,?,?)",
            (row["session_key"], str(message["message_id"]), content[:6000], now))
        if inserted.rowcount:
            connection.execute(
                "UPDATE new_friend_sessions SET revision=revision+1,ready_at=?,due_at=NULL,updated_at=?,model_attempts=0 "
                "WHERE session_key=?", (now + QUIET_SECONDS, now, row["session_key"]))


class NewFriendStore:
    """所有短事务复用 Database.transaction，不持数据库锁等待模型或网络。"""

    def __init__(self, db: Database, *, clock=None):
        self.db, self.clock = db, clock or time.time

    def _owned(self, connection, row: dict, *, check_lease: bool = True) -> dict | None:
        current = connection.execute(
            "SELECT * FROM new_friend_sessions WHERE session_key=? AND created_at=? AND owner=?",
            (row["session_key"], row["created_at"], row["owner"])).fetchone()
        if not current or (check_lease and float(current["lease_until"] or 0) <= self.clock()):
            return None
        return dict(current)

    def _unknown(self, connection, row: dict, output: dict, error: str, result: dict | None = None) -> None:
        if not self._owned(connection, row, check_lease=False):
            return
        changed = connection.execute(
            "UPDATE new_friend_sends SET status='unknown',error=?,result_json=? "
            "WHERE id=? AND session_key=? AND status='sending'",
            (error, _json(result) if result is not None else None, output["id"], row["session_key"]))
        if not changed.rowcount:
            return
        if output["kind"] == "create_group":
            table_sync.enqueue_group(connection, row, result or {}, self.clock())
        connection.execute(
            "UPDATE new_friend_sessions SET status='unknown',error=?,owner=NULL,lease_until=NULL,due_at=NULL,updated_at=? "
            "WHERE session_key=? AND owner=?", (error, self.clock(), row["session_key"], row["owner"]))

    @active_task
    def claim(self) -> dict | None:
        now, owner = self.clock(), uuid.uuid4().hex
        with self.db.transaction() as connection:
            # 过期外发不可重新提交，即使当前进程没有走过启动恢复也一样。
            interrupted = connection.execute(
                "SELECT s.* FROM new_friend_sessions s WHERE s.status='delivering' "
                "AND COALESCE(s.lease_until,0)<=? AND EXISTS(SELECT 1 FROM new_friend_sends o "
                "WHERE o.session_key=s.session_key AND o.status='sending')", (now,)).fetchall()
            for item in interrupted:
                _recover_sending(connection, dict(item), now)
            candidates = connection.execute(
                "SELECT * FROM new_friend_sessions WHERE status IN ('pending_open','awaiting_reply','awaiting_d2','delivering') "
                "AND COALESCE(lease_until,0)<=? ORDER BY ready_at,created_at", (now,)).fetchall()
            for item in candidates:
                row = dict(item)
                decision, _ = _admit(connection, row)
                if decision == "cancel":
                    _cancel(connection, row, now, "disabled_or_scope_changed")
                    continue
                if row["ready_at"] > now:
                    continue
                inputs = [dict(value) for value in connection.execute(
                    "SELECT * FROM new_friend_inputs WHERE session_key=? AND status='pending' ORDER BY id",
                    (row["session_key"],))]
                if row["status"] not in ("pending_open", "delivering") and not inputs and (row["due_at"] is None or row["due_at"] > now):
                    continue
                if decision == "wait":
                    connection.execute("UPDATE new_friend_sessions SET ready_at=? WHERE session_key=?", (now + 5, row["session_key"]))
                    continue
                connection.execute("UPDATE new_friend_sessions SET owner=?,lease_until=? WHERE session_key=?",
                                   (owner, now + LEASE_SECONDS, row["session_key"]))
                return {**row, "owner": owner, "lease_until": now + LEASE_SECONDS, "inputs": inputs}
        return None

    @active_task
    def model_current(self, row: dict) -> bool:
        with self.db.transaction() as connection:
            current = self._owned(connection, row)
            if not current:
                return False
            decision, _ = _admit(connection, current)
            if decision == "cancel":
                _cancel(connection, current, self.clock(), "disabled_or_scope_changed")
                return False
            if decision != "allow" or current["revision"] != row["revision"] or current["status"] != row["status"]:
                self._release(connection, row, 0)
                return False
            return True

    def _release(self, connection, row: dict, delay: float) -> None:
        connection.execute(
            "UPDATE new_friend_sessions SET owner=NULL,lease_until=NULL,ready_at=MAX(ready_at,?) "
            "WHERE session_key=? AND created_at=? AND owner=?",
            (self.clock() + delay, row["session_key"], row["created_at"], row["owner"]))

    @active_task
    def plan(self, row: dict, state: dict, action: str, messages: list[tuple[str, str]]) -> bool:
        with self.db.transaction() as connection:
            current = self._owned(connection, row)
            if not current:
                return False
            decision, _ = _admit(connection, current)
            if decision == "cancel":
                _cancel(connection, current, self.clock(), "disabled_or_scope_changed")
                return False
            if decision != "allow" or current["revision"] != row["revision"] or current["status"] != row["status"]:
                self._release(connection, row, 0)
                return False
            pending = {"action": action, "before_status": row["status"],
                       "input_ids": [item["id"] for item in row["inputs"]], "state": state,
                       "first_send_id": 2**63 - 1}
            for item in row["inputs"]:
                connection.execute("UPDATE new_friend_inputs SET status='planned' WHERE id=?", (item["id"],))
            for kind, content in messages:
                cursor = connection.execute(
                    "INSERT INTO new_friend_sends(session_key,kind,content,created_at) VALUES (?,?,?,?)",
                    (row["session_key"], kind, content, self.clock()))
                pending["first_send_id"] = min(pending["first_send_id"], int(cursor.lastrowid))
            saved = json.loads(current["state_json"])
            saved["pending"] = pending
            connection.execute(
                "UPDATE new_friend_sessions SET status='delivering',state_json=?,plan_revision=?,model_attempts=0,error=NULL,"
                "updated_at=? WHERE session_key=?", (_json(saved), row["revision"], self.clock(), row["session_key"]))
            return True

    def _before_send(self, row: dict) -> tuple[dict, dict] | None:
        with self.db.transaction() as connection:
            current = self._owned(connection, row)
            if not current or current["status"] != "delivering":
                return None
            decision, account = _admit(connection, current)
            if decision == "cancel":
                _cancel(connection, current, self.clock(), "disabled_or_scope_changed")
                return None
            if decision != "allow":
                self._release(connection, row, 5)
                return None
            state = json.loads(current["state_json"])
            pending = state["pending"]
            remaining = connection.execute(
                "SELECT * FROM new_friend_sends WHERE session_key=? AND status='pending' ORDER BY id LIMIT 1",
                (row["session_key"],)).fetchone()
            if not remaining:
                return None
            sent = connection.execute(
                "SELECT 1 FROM new_friend_sends WHERE session_key=? AND id>=? AND status='sent' LIMIT 1",
                (row["session_key"], pending["first_send_id"])).fetchone()
            if current["revision"] != current["plan_revision"]:
                if not sent:
                    connection.execute("UPDATE new_friend_sends SET status='cancelled' WHERE session_key=? AND status='pending'", (row["session_key"],))
                    for item in pending["input_ids"]:
                        connection.execute("UPDATE new_friend_inputs SET status='pending' WHERE id=?", (item,))
                    state.pop("pending")
                    connection.execute(
                        "UPDATE new_friend_sessions SET status=?,state_json=?,plan_revision=NULL,owner=NULL,lease_until=NULL "
                        "WHERE session_key=?", (pending["before_status"], _json(state), row["session_key"]))
                    return None
                if remaining["kind"] == "create_group":
                    _cancel(connection, current, self.clock(), "new_reply_before_group")
                    return None
            connection.execute("UPDATE new_friend_sends SET status='sending',error=NULL WHERE id=? AND status='pending'", (remaining["id"],))
            connection.execute("UPDATE new_friend_sessions SET lease_until=? WHERE session_key=? AND owner=?",
                               (self.clock() + LEASE_SECONDS, row["session_key"], row["owner"]))
            return dict(remaining), account

    def checkpoint_group_request(self, row: dict, output: dict, request: dict, account: dict, members: list,
                                 greeting: str) -> bool:
        """由 helper 紧贴建群请求调用，外层仍持有同一次 active_work。"""
        from .new_friend_groups import GroupNotReady
        with self.db.transaction() as connection:
            current = self._owned(connection, row)
            if not current or current["status"] != "delivering":
                raise GroupNotReady("flow_claim_changed", "流程领取已失效，尚未发送建群请求")
            decision, latest_account = _admit(connection, current)
            if decision == "cancel" or current["revision"] != current["plan_revision"]:
                reason = "disabled_or_scope_changed" if decision == "cancel" else "new_reply_before_group"
                _cancel(connection, current, self.clock(), reason)
                connection.execute(
                    "UPDATE new_friend_sends SET status='cancelled',error=? WHERE id=? AND session_key=? AND status='sending'",
                    (reason, output["id"], row["session_key"]))
            elif decision == "allow":
                if any(latest_account[key] != account[key] for key in ("user_id", "node_ip", "client_id", "http_port")):
                    raise GroupNotReady("account_location_changed", "账号位置已改变，等待按最新地址准备建群")
                latest_members = (_settings(latest_account["workspace_settings"]).get("newFriendMembers") or {}).get(
                    str(current["account_id"]), [])
                if latest_members != members:
                    raise GroupNotReady("group_members_changed", "固定成员已改变，等待按新选择准备建群")
                if _group_greeting(_settings(latest_account["workspace_settings"])) != greeting:
                    raise GroupNotReady("group_greeting_changed", "入群招呼语已改变，等待按新设置准备建群")
                request = {**request, "group_greeting": greeting}
                changed = connection.execute(
                    "UPDATE new_friend_sends SET request_json=? WHERE id=? AND session_key=? "
                    "AND kind='create_group' AND status='sending'", (_json(request), output["id"], row["session_key"]))
                if changed.rowcount:
                    return True
        # 在事务提交后抛出；否则 Database 会把上面的取消检查点一并回滚。
        raise GroupNotReady("flow_changed_before_group", "流程或账号状态已改变，尚未发送建群请求")

    def _sent(self, row: dict, output: dict, account: dict, result: dict | None, *, greeting: str = "") -> None:
        with self.db.transaction() as connection:
            current = self._owned(connection, row)
            if not current or current["status"] != "delivering":
                raise RuntimeError("外发后流程领取已失效，请人工核对结果")
            changed = connection.execute(
                "UPDATE new_friend_sends SET status='sent',sent_at=?,result_json=?,error=NULL "
                "WHERE id=? AND session_key=? AND status='sending'",
                (self.clock(), _json(result) if result is not None else None, output["id"], row["session_key"]))
            if not changed.rowcount:
                raise RuntimeError("外发检查点已改变，请人工核对结果")
            if output["kind"] == "create_group":
                table_sync.enqueue_group(connection, current, result or {}, self.clock())
                connection.execute(
                    "INSERT INTO new_friend_sends(session_key,kind,content,request_json,created_at) "
                    "VALUES (?,'group_greeting',?,?,?)",
                    (row["session_key"], greeting,
                     _json({"wecom_conversation_id": result["group_id"], "group_send_id": output["id"]}), self.clock()))
            else:
                from .api import record_sent
                conversation_id = current["conversation_id"]
                if output["kind"] == "group_greeting":
                    target = json.loads(output["request_json"])["wecom_conversation_id"]
                    conversation = ensure_conversation(
                        connection, account["id"], target, client_id=account["client_id"], conversation_type="group")
                    conversation_id = conversation["conversation_id"]
                record_sent(self.db, conversation_id, account, output["content"], "text")

    def _defer_group(self, row: dict, output: dict, error: str) -> None:
        with self.db.transaction() as connection:
            current = self._owned(connection, row, check_lease=False)
            if not current or current["status"] != "delivering":
                return
            connection.execute(
                "UPDATE new_friend_sends SET status='pending',error=? WHERE id=? AND session_key=? AND status='sending'",
                (error, output["id"], row["session_key"]))
            connection.execute(
                "UPDATE new_friend_sessions SET error=?,updated_at=? WHERE session_key=? AND owner=?",
                (error, self.clock(), row["session_key"], row["owner"]))
            self._release(connection, row, GROUP_RETRY_SECONDS)

    def _finish_delivery(self, row: dict) -> None:
        now = self.clock()
        with self.db.transaction() as connection:
            current = self._owned(connection, row)
            if not current or current["status"] != "delivering":
                return
            if connection.execute(
                    "SELECT 1 FROM new_friend_sends WHERE session_key=? AND status IN ('pending','sending','unknown')",
                    (row["session_key"],)).fetchone():
                return
            plan = json.loads(current["state_json"])["pending"]
            state = plan["state"]
            for item in connection.execute(
                    "SELECT * FROM new_friend_sends WHERE session_key=? AND id>=? AND status='sent' ORDER BY id",
                    (row["session_key"], plan["first_send_id"])):
                if item["kind"] == "create_group":
                    state["group"] = json.loads(item["result_json"] or "{}")
                    continue
                if item["kind"] == "group_greeting":
                    continue
                state["history"].append({"role": "assistant", "content": item["content"]})
                if item["kind"] == "first":
                    state["first_message"] = item["content"]
            for item in plan["input_ids"]:
                connection.execute("UPDATE new_friend_inputs SET status='consumed' WHERE id=?", (item,))
            status, phase, due = "completed", "finished", None
            if plan["action"] == "opening":
                status, phase, due = "awaiting_reply", "initial", now + DEFAULTS["followup_minutes"] * 60
            elif plan["action"] == "await_d2":
                status, phase, due = "awaiting_d2", "d2_followup", now + DEFAULTS["d2_wait_minutes"] * 60
            if connection.execute(
                    "SELECT 1 FROM new_friend_inputs WHERE session_key=? AND status='pending'", (row["session_key"],)).fetchone():
                due = None
            connection.execute(
                "UPDATE new_friend_sessions SET status=?,phase=?,state_json=?,due_at=?,owner=NULL,lease_until=NULL,"
                "error=NULL,ready_at=MAX(ready_at,?),updated_at=? WHERE session_key=? AND owner=?",
                (status, phase, _json(state), due, now, now, row["session_key"], row["owner"]))
            if status == "completed":
                completed = {**current, "status": status, "phase": phase, "state_json": _json(state), "updated_at": now}
                new_friend_notify.enqueue(connection, completed, state, plan["action"], now)

    @active_task
    def deliver(self, row: dict, *, send=None, create_group=None) -> None:
        """检查点、请求、结果提交共持活动锁；每次请求前重新读取账号位置。"""
        from . import wecom
        from .new_friend_groups import GroupNotReady, create_group as default_create_group
        def default_send(account, target, text):
            response = wecom.send_text(
                account["node_ip"], int(account["client_id"]), target, text, http_port=account.get("http_port"))
            data = response.get("data") if isinstance(response, dict) else None
            if isinstance(data, dict) and data.get("error_code") not in (None, "", 0, "0"):
                raise RuntimeError(f"微灵文本发送未确认（错误码 {data['error_code']}），请人工核对")
        send = send or default_send
        create_group = create_group or default_create_group
        for _ in range(3):
            prepared = self._before_send(row)
            if prepared is None:
                break
            output, account = prepared
            result, greeting = None, ""
            try:
                if output["kind"] == "create_group":
                    settings = _settings(account["workspace_settings"])
                    members = (settings.get("newFriendMembers") or {}).get(str(row["account_id"]), [])
                    greeting = _group_greeting(settings)
                    result = create_group(
                        account, row["peer_id"], row["wecom_conversation_id"], members,
                        before_create=lambda request: self.checkpoint_group_request(
                            row, output, request, account, members, greeting))
                    if (not isinstance(result, dict) or result.get("confirmed") is not True
                            or not str(result.get("group_id") or "").startswith("R:")
                            or len(str(result.get("group_id") or "")) <= 2):
                        raise RuntimeError("建群结果未确认，请人工核对")
                else:
                    target = row["wecom_conversation_id"]
                    if output["kind"] == "group_greeting":
                        request = json.loads(output["request_json"] or "{}")
                        target = request.get("wecom_conversation_id")
                        group = self.db.query_one(
                            "SELECT result_json FROM new_friend_sends WHERE id=? AND session_key=? "
                            "AND kind='create_group' AND status='sent'",
                            (request.get("group_send_id"), row["session_key"]))
                        if (not isinstance(target, str) or not target.startswith("R:") or len(target) <= 2
                                or not group or json.loads(group["result_json"] or "{}").get("group_id") != target):
                            raise RuntimeError("入群招呼语缺少已确认的目标群，请核对建群结果")
                    send(account, target, output["content"])
                self._sent(row, output, account, result, greeting=greeting)
            except GroupNotReady as exc:
                if output["kind"] == "create_group":
                    self._defer_group(row, output, str(exc))
                else:
                    with self.db.transaction() as connection:
                        self._unknown(connection, row, output, str(exc))
                return
            except Exception as exc:
                attached = getattr(exc, "result", None)
                result = attached if isinstance(attached, dict) else result
                with self.db.transaction() as connection:
                    self._unknown(connection, row, output, str(exc)[:1000] or type(exc).__name__, result)
                return
        self._finish_delivery(row)

    @active_task
    def model_failed(self, row: dict, exc: Exception) -> None:
        with self.db.transaction() as connection:
            current = self._owned(connection, row, check_lease=False)
            if not current:
                return
            if current["revision"] != row["revision"]:
                self._release(connection, row, 0)
                return
            connection.execute(
                "UPDATE new_friend_sessions SET model_attempts=model_attempts+1,error=?,"
                "status=CASE WHEN model_attempts+1>=? THEN 'error' ELSE status END,"
                "owner=NULL,lease_until=NULL,ready_at=?,updated_at=? WHERE session_key=? AND owner=?",
                (str(exc)[:1000] or type(exc).__name__, MAX_MODEL_ATTEMPTS, self.clock() + 30,
                 self.clock(), row["session_key"], row["owner"]))


@active_task
def completion_client(db: Database, secrets, config: dict):
    from .assets_api import load_ai_asset
    from .sku.normalizer import ChatCompletionClient
    url, key = load_ai_asset(db, secrets, int(config.get("newFriendAsset") or 0))
    return ChatCompletionClient(url, DEFAULT_MODEL,
                                {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}, timeout=180)


def process_once(db: Database, secrets=None, *, model=None, send=None, create_group=None) -> bool:
    """独立工作单元；可注入模型/发送/建群适配器做无网络测试。"""
    store = NewFriendStore(db)
    row = store.claim()
    if row is None:
        return False
    try:
        if row["status"] != "delivering":
            state, config = json.loads(row["state_json"]), json.loads(row["config_json"])
            inputs = row["inputs"]
            if inputs:
                latest = "\n".join(item["content"] for item in inputs)[:12000]
                state["history"].append({"role": "customer", "content": latest})
                data = {"first_message": state["first_message"], "history": state["history"][-20:],
                        "latest_reply": latest, "session": {"phase": row["phase"],
                        "refusal_count": state["refusal_count"], "demand": state["demand"]},
                        "branch_definitions": BRANCHES}
                if model is None:
                    client = completion_client(db, secrets, config)
                    if client is None:
                        return True
                    model = lambda prompt, payload, stage: client.complete_json(prompt, payload, stage=stage)

                def ask(prompt, payload, stage):
                    # 此处不持有活动锁；切换后的迟到结果由 plan 再核对租约和消息版本。
                    if not backend_is_active() or not store.model_current(row):
                        return None
                    return model(prompt, payload, stage)

                value = ask(DEFAULTS["intent_prompt"], data, "classification")
                if value is None:
                    return True
                classification = normalize_classification(row["phase"], classify_result(value))
                action = branch_action(row["phase"], classification)
                state.update(last_classification=classification, last_intent=classification["intent"], last_action=action,
                             demand=classification["demand"],
                             refusal_count=state["refusal_count"] + int(classification["is_refusal"]))
                if action == "complete_group":
                    state["completion_reason"] = "customer_agreed" if row["phase"] == "d2_followup" else "business_branch"
                elif action in ("handoff", "stop_contact", "finish"):
                    state["completion_reason"] = {"handoff": "other_intent", "stop_contact": "repeated_refusal",
                                                  "finish": "no_clear_agreement"}[action]
                messages = []
                if action not in ("stop_contact", "finish"):
                    writer = {**data, "classification": classification,
                              "branch_reference": DEFAULTS["branch_references"][classification["intent"]], "next_action": action}
                    value = ask(DEFAULTS["reply_prompt"], writer, "generation")
                    if value is None:
                        return True
                    messages.append(("reply", reply_text(value)))
                if action == "complete_group":
                    messages.append(("create_group", ""))
            elif row["status"] == "pending_open":
                action, messages = "opening", [("first", DEFAULTS["first_message"])]
            elif row["status"] == "awaiting_reply":
                action = "complete_group"
                state.update(last_action=action, last_intent="F", completion_reason="opening_timeout")
                messages = [("followup", DEFAULTS["branch_references"]["F"]), ("create_group", "")]
            else:
                action, messages = "complete_group", [("create_group", "")]
                state.update(last_action=action, last_intent="D2", completion_reason="d2_timeout")
            if not store.plan(row, state, action, messages):
                return True
        store.deliver(row, send=send, create_group=create_group)
    except Exception as exc:
        store.model_failed(row, exc)
        logger.warning("新好友流程处理失败 session=%s：%s", row["session_key"], exc)
    return True


def _recover_sending(connection, row: dict, now: float) -> None:
    connection.execute(
        "UPDATE new_friend_sends SET status='unknown',error='interrupted_send' WHERE session_key=? AND status='sending'",
        (row["session_key"],))
    connection.execute(
        "UPDATE new_friend_sessions SET status='unknown',error='send_outcome_unknown',owner=NULL,lease_until=NULL,"
        "due_at=NULL,updated_at=? WHERE session_key=?", (now, row["session_key"]))


@active_task
def recover(db: Database) -> None:
    """生效时隔离结果不明的外发，模型和未发送的持久计划可以重新领取。"""
    now = time.time()
    with db.transaction() as connection:
        rows = connection.execute(
            "SELECT s.* FROM new_friend_sessions s WHERE EXISTS(SELECT 1 FROM new_friend_sends o "
            "WHERE o.session_key=s.session_key AND o.status='sending')").fetchall()
        for row in rows:
            _recover_sending(connection, dict(row), now)
        connection.execute(
            "UPDATE new_friend_sessions SET owner=NULL,lease_until=NULL,updated_at=? "
            "WHERE status IN ('pending_open','awaiting_reply','awaiting_d2','delivering')", (now,))


def _sync_row(connection, key: str, created_at: float) -> dict:
    row = connection.execute(
        "SELECT * FROM new_friend_table_outbox WHERE session_key=? AND source_created_at=? "
        "ORDER BY event_seq DESC,id DESC LIMIT 1", (key, created_at)).fetchone()
    return dict(row) if row else {}


def _sync_busy(connection, key: str, created_at: float) -> bool:
    return bool(connection.execute(
        "SELECT 1 FROM new_friend_table_outbox WHERE session_key=? AND source_created_at=? "
        "AND (status IN ('processing','sending') OR COALESCE(claim_token,'')<>'') LIMIT 1", (key, created_at)).fetchone())


def _result_notification(connection, key: str, created_at: float) -> dict:
    row = connection.execute(
        "SELECT * FROM new_friend_result_notifications WHERE session_key=? AND source_created_at=?",
        (key, created_at)).fetchone()
    return dict(row) if row else {}


def _result_busy(connection, key: str, created_at: float) -> bool:
    return bool(connection.execute(
        "SELECT 1 FROM new_friend_result_notifications WHERE session_key=? AND source_created_at=? AND status='sending'",
        (key, created_at)).fetchone())


def _requires_review(connection, row) -> bool:
    return bool(row["status"] == "unknown" or connection.execute(
        "SELECT 1 FROM new_friend_sends WHERE session_key=? AND kind='create_group' AND status='unknown' LIMIT 1",
        (row["session_key"],)).fetchone() or connection.execute(
        "SELECT 1 FROM new_friend_table_outbox WHERE session_key=? AND source_created_at=? "
        "AND status IN ('waiting_confirmation','needs_review') LIMIT 1",
        (row["session_key"], row["created_at"])).fetchone())


def records(db: Database, workspace_id: int, limit: int = 20, offset: int = 0) -> dict:
    limit, offset = max(1, min(100, int(limit))), max(0, int(offset))
    items = []
    with db.connection() as connection:
        total = int(connection.execute("SELECT COUNT(*) FROM new_friend_sessions WHERE workspace_id=?", (int(workspace_id),)).fetchone()[0])
        rows = connection.execute(
            "SELECT s.*,c.display_name,a.username FROM new_friend_sessions s "
            "LEFT JOIN conversations c ON c.conversation_id=s.conversation_id AND c.account_id=CAST(s.account_id AS TEXT) "
            "LEFT JOIN accounts a ON a.id=s.account_id WHERE s.workspace_id=? "
            "ORDER BY s.created_at DESC,s.rowid DESC LIMIT ? OFFSET ?", (int(workspace_id), limit, offset)).fetchall()
        for row in rows:
            state = json.loads(row["state_json"])
            group = connection.execute(
                "SELECT * FROM new_friend_sends WHERE session_key=? AND kind='create_group' ORDER BY id DESC LIMIT 1",
                (row["session_key"],)).fetchone()
            result = json.loads(group["result_json"] or "{}") if group else {}
            greeting = connection.execute(
                "SELECT status,error,request_json FROM new_friend_sends "
                "WHERE session_key=? AND kind='group_greeting' ORDER BY id DESC LIMIT 1",
                (row["session_key"],)).fetchone()
            greeting_target = json.loads(greeting["request_json"] or "{}").get("wecom_conversation_id", "") if greeting else ""
            sync = _sync_row(connection, row["session_key"], row["created_at"])
            result_notify = _result_notification(connection, row["session_key"], row["created_at"])
            busy = bool(row["owner"] or connection.execute(
                "SELECT 1 FROM new_friend_sends WHERE session_key=? AND status='sending' LIMIT 1",
                (row["session_key"],)).fetchone() or _sync_busy(connection, row["session_key"], row["created_at"])
                or _result_busy(connection, row["session_key"], row["created_at"]))
            name = valid_peer_name(row["display_name"], row["peer_id"], row["self_user_id"], row["username"])
            items.append({
                "session_key": row["session_key"], "workspace_id": row["workspace_id"], "account_id": row["account_id"],
                "conversation_id": row["conversation_id"], "wecom_conversation_id": row["wecom_conversation_id"],
                "peer_id": row["peer_id"], "customer_name": name or state.get("customer_name") or row["peer_id"],
                "status": row["status"], "phase": row["phase"], "error": row["error"] or "",
                "intent": state.get("last_intent", ""), "created_at": row["created_at"], "updated_at": row["updated_at"],
                "group_status": group["status"] if group else "", "group_error": (group["error"] or "") if group else "",
                "group_id": result.get("group_id") or "", "group_result": result, "simulated": result.get("simulated") is True,
                "greeting_status": greeting["status"] if greeting else "",
                "greeting_error": (greeting["error"] or "") if greeting else "", "greeting_target": greeting_target,
                "sync_status": sync.get("status", ""), "sync_stage": sync.get("stage", ""),
                "sync_error": sync.get("last_error") or "", "sync_result": sync.get("record_id") or "",
                "result_notify_status": result_notify.get("status", ""),
                "result_notify_error": result_notify.get("error", ""),
                "result_outcome": result_notify.get("outcome", ""),
                "requires_review": _requires_review(connection, row),
                "can_clear": not busy, "clear_block_reason": "流程或同步正在处理，请稍后刷新再清除" if busy else "",
            })
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def clear_record(db: Database, workspace_id: int, session_key: str, created_at: float, reviewed: bool = False) -> bool:
    """清除指定版本的空闲流程；未知结果须先明确核对，聊天记录保留。"""
    with active_work() as admitted:
        if not admitted:
            return False
        with db.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM new_friend_sessions WHERE session_key=? AND workspace_id=? AND created_at=?",
                (session_key, int(workspace_id), created_at)).fetchone()
            if not row or row["owner"] or connection.execute(
                    "SELECT 1 FROM new_friend_sends WHERE session_key=? AND status='sending' LIMIT 1",
                    (session_key,)).fetchone() or _sync_busy(connection, session_key, created_at) or _result_busy(connection, session_key, created_at):
                return False
            if _requires_review(connection, row) and not reviewed:
                return False
            now = time.time()
            table_sync.cancel_run(connection, session_key, created_at, now, reviewed=reviewed)
            connection.execute(
                "UPDATE new_friend_result_notifications SET status='cancelled',error='流程记录已清除，取消待发提醒',updated_at=? "
                "WHERE session_key=? AND source_created_at=? AND status='pending'", (now, session_key, created_at))
            connection.execute("DELETE FROM new_friend_inputs WHERE session_key=?", (session_key,))
            connection.execute("DELETE FROM new_friend_sends WHERE session_key=?", (session_key,))
            connection.execute("DELETE FROM new_friend_sessions WHERE session_key=? AND created_at=?", (session_key, created_at))
            return True


_start_lock = threading.Lock()
_started_databases: set[str] = set()


def on_start(db: Database, secrets) -> None:
    """进程启动时只建独立轮询；恢复由主程序在首次生效/切换生效时调用。"""
    identity = str(db.path.resolve())
    with _start_lock:
        if identity in _started_databases:
            return
        _started_databases.add(identity)
    def loop():
        while True:
            try:
                processed = process_once(db, secrets)
            except Exception:
                logger.exception("新好友流程后台轮询失败")
                processed = False
            time.sleep(0.2 if processed else 1)
    try:
        threading.Thread(target=loop, daemon=True, name="new-friend-worker").start()
    except BaseException:
        with _start_lock:
            _started_databases.discard(identity)
        raise
