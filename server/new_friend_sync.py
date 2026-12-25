"""新好友客户表的两阶段同步：应用机器人、持久 outbox、未知写入只回读。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import wecom
from .conversation_identity import valid_peer_name
from .db import Database
from .feishu import FeishuBot, FeishuError, FeishuPaginationError, parse_bitable_url
from .runtime_paths import active_work

logger = logging.getLogger("qimu.new_friend_sync")
BASE_TOKEN = "WzxEb6xqzaMYAKsVIAmcsdkinid"
TABLE_ID = "tblA3VYjWdCD6lCH"
OWNER_ID = "1688857821845826"
OWNER_NAME = "侠客汇自由市场运营"
CONTACT_STATUS = "已建联-端内跳转"
BEIJING = timezone(timedelta(hours=8))
WRITABLE_FIELDS = ("客户Key", "是否建联", "建联日", "群id", "负责企微id", "负责企微")
NICKNAME_FIELD = "昵称"
FIELD_TYPES = {**dict(zip(WRITABLE_FIELDS, (1, 3, 5, 1, 3, 3))), NICKNAME_FIELD: 1}
FIXED_SELECTS = {"是否建联": CONTACT_STATUS, "负责企微id": OWNER_ID, "负责企微": OWNER_NAME}
CONFIRM_ATTEMPTS = 3

# 由主程序合并进 schema.sql；登记函数绝不自行提交调用方的事务。
SCHEMA = """
CREATE TABLE IF NOT EXISTS new_friend_table_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key TEXT NOT NULL, source_created_at REAL NOT NULL,
    workspace_id INTEGER NOT NULL, account_id INTEGER NOT NULL, peer_id TEXT NOT NULL,
    event_seq INTEGER NOT NULL, stage TEXT NOT NULL,
    binding_json TEXT NOT NULL, fields_json TEXT NOT NULL, target_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', record_id TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL DEFAULT 0,
    claim_token TEXT NOT NULL DEFAULT '', last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    UNIQUE(session_key, source_created_at, event_seq)
);
CREATE INDEX IF NOT EXISTS idx_new_friend_table_due
    ON new_friend_table_outbox(status, next_attempt_at, id);
CREATE INDEX IF NOT EXISTS idx_new_friend_table_customer
    ON new_friend_table_outbox(target_key, peer_id, id);
"""

ERRORS = {
    "configuration": "账号分组或客户表绑定已变化，旧任务已停止",
    "paused": "新好友开关已关闭，等待原分组和绑定恢复启用后继续",
    "schema": "客户表列类型或固定选项不符合配置，请核对表结构",
    "nickname_schema": "客户表缺少文本类型的「昵称」列或列定义不唯一，未提交写入",
    "target": "客户表地址没有指向已批准的客户表，已停止写入",
    "duplicate_customer_key": "客户Key匹配多条或分页结果不完整，请人工核对",
    "invalid_response": "飞书客户表读取结果与精确查询不符，请人工核对",
    "invalid_fields": "客户表同步字段不符合配置，未提交写入",
    "request_failed": "飞书请求未完成，稍后重试",
    "write_outcome_unknown": "客户表写入结果不确定，正在回读确认，不会重复提交",
    "confirmation_required": "无法确认此前客户表写入结果，请人工核对",
    "cancelled_after_submit": "流程已取消，但客户表请求可能已提交，请人工核对",
}


class SyncError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(ERRORS[code])


class _LostClaim(Exception):
    """待机或领取已失效；旧执行者不能落库，也不能继续请求。"""


class _Paused(Exception):
    """仅总开关关闭；保留队列，开启原绑定后继续。"""


def _json_object(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    try:
        result = json.loads(value or "{}")
    except (ValueError, TypeError):
        return {}
    return result if isinstance(result, dict) else {}


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 512 and not any(
        char.isspace() or unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)


def _customer_key(value: Any) -> bool:
    return _identifier(value) and not value.upper().startswith(("S:", "R:"))


def _group_id(value: Any) -> bool:
    return _identifier(value) and value.startswith("R:") and len(value) > 2


def _record_id(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"rec[A-Za-z0-9_-]+", value) is not None


def _binding(connection, config: dict) -> dict:
    try:
        table_id, bot_id = int(config.get("newFriendTableId") or 0), int(config.get("newFriendTableBot") or 0)
    except (TypeError, ValueError):
        raise SyncError("configuration") from None
    url = str(config.get("newFriendTableUrl") or "").strip()
    table = connection.execute("SELECT config FROM assets WHERE id=? AND kind='table'", (table_id,)).fetchone()
    bot = connection.execute("SELECT config FROM assets WHERE id=? AND kind='feishu'", (bot_id,)).fetchone()
    if (not table or not bot or not url or _json_object(table["config"]).get("url", "").strip() != url
            or not _json_object(bot["config"]).get("appId")):
        raise SyncError("configuration")
    try:
        kind, document, target_table = parse_bitable_url(url)
    except FeishuError:
        raise SyncError("target") from None
    if target_table != TABLE_ID or (kind == "base" and document != BASE_TOKEN):
        raise SyncError("target")
    return {"table_asset_id": table_id, "table_url": url, "bot_asset_id": bot_id,
            "bot_app_id": str(_json_object(bot["config"])["appId"])}


def _enqueue(connection, session: dict, now: float, group_id: str = "") -> int | None:
    config = _json_object(session.get("config_json"))
    if not _customer_key(session.get("peer_id")):
        return None
    fields = {"客户Key": session["peer_id"], "是否建联": CONTACT_STATUS,
              "建联日": int(datetime.fromtimestamp(float(session["created_at"]), BEIJING)
                         .replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)}
    status, error, binding = "pending", "", {}
    # 群阶段继承同一轮首次登记的绑定和建联日，不能随设置或重试日期漂移。
    contact = connection.execute(
        "SELECT binding_json,fields_json,status,last_error FROM new_friend_table_outbox "
        "WHERE session_key=? AND source_created_at=? AND event_seq=1",
        (session["session_key"], session["created_at"])).fetchone() if group_id else None
    if contact:
        binding = _json_object(contact["binding_json"])
        fields = {key: value for key, value in _json_object(contact["fields_json"]).items()
                  if key in WRITABLE_FIELDS[:3]}
        if contact["status"] == "failed":
            status, error = "failed", contact["last_error"]
        elif not binding:
            status, error = "failed", ERRORS["configuration"]
    else:
        try:
            binding = _binding(connection, config)
        except SyncError as exc:
            status, error = "failed", str(exc)
    if group_id:
        fields.update({"群id": group_id, "负责企微id": OWNER_ID, "负责企微": OWNER_NAME})
    cursor = connection.execute(
        "INSERT OR IGNORE INTO new_friend_table_outbox "
        "(session_key,source_created_at,workspace_id,account_id,peer_id,event_seq,stage,"
        "binding_json,fields_json,target_key,status,last_error,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (session["session_key"], session["created_at"], int(session["workspace_id"]), int(session["account_id"]),
         session["peer_id"], 2 if group_id else 1, "group" if group_id else "contact",
         json.dumps(binding, ensure_ascii=False), json.dumps(fields, ensure_ascii=False),
         BASE_TOKEN + "/" + TABLE_ID, status, error, now, now))
    return cursor.lastrowid if cursor.rowcount else None


def enqueue_contact(connection, session_dict: dict, now: float) -> int | None:
    """在流程引擎的现有事务内登记首阶段，不调用网络、不提交。"""
    return _enqueue(connection, dict(session_dict), now)


def enqueue_group(connection, session_dict: dict, result_dict: dict | None, now: float) -> int | None:
    """有真实群 ID 就登记；成员未确认也登记，模拟或无 ID 不登记。"""
    if not isinstance(result_dict, dict) or result_dict.get("simulated") or not _group_id(result_dict.get("group_id")):
        return None
    return _enqueue(connection, dict(session_dict), now, result_dict["group_id"])


def cancel_run(connection, session_key: str, created_at: float, now: float, *, reviewed: bool = False) -> None:
    """取消本轮任务；仅人工确认过的空闲未知任务可以解除核对屏障。"""
    if reviewed:
        connection.execute(
            "UPDATE new_friend_table_outbox SET status='cancelled',last_error='',updated_at=? "
            "WHERE session_key=? AND source_created_at=? AND status IN ('waiting_confirmation','needs_review') "
            "AND claim_token=''", (now, session_key, created_at))
    connection.execute(
        "UPDATE new_friend_table_outbox SET status=CASE WHEN status IN "
        "('sending','waiting_confirmation','needs_review') THEN 'needs_review' ELSE 'cancelled' END,"
        "last_error=CASE WHEN status IN ('sending','waiting_confirmation','needs_review') THEN ? ELSE last_error END,"
        "claim_token=CASE WHEN status IN ('sending','waiting_confirmation','needs_review') THEN claim_token ELSE '' END,"
        "updated_at=? WHERE session_key=? AND source_created_at=? AND status NOT IN ('synced','cancelled')",
        (ERRORS["cancelled_after_submit"], now, session_key, created_at))


def _current(connection, row: dict) -> None:
    task = connection.execute("SELECT claim_token,status FROM new_friend_table_outbox WHERE id=?", (row["id"],)).fetchone()
    if (not task or task["claim_token"] != row["claim_token"] or not row["claim_token"]
            or task["status"] not in {"processing", "sending", "waiting_confirmation"}):
        raise _LostClaim()
    session = connection.execute(
        "SELECT created_at,workspace_id,account_id,peer_id,config_json FROM new_friend_sessions WHERE session_key=?",
        (row["session_key"],)).fetchone()
    workspace = connection.execute(
        "SELECT w.settings FROM workspaces w JOIN workspace_accounts wa ON wa.workspace_id=w.id "
        "WHERE wa.account_id=? AND w.id=?", (row["account_id"], row["workspace_id"])).fetchone()
    if (not session or session["created_at"] != row["source_created_at"] or not workspace
            or session["workspace_id"] != row["workspace_id"] or session["account_id"] != row["account_id"]
            or session["peer_id"] != row["peer_id"]):
        raise SyncError("configuration")
    expected = _json_object(row["binding_json"])
    settings = _json_object(workspace["settings"])
    for config in (_json_object(session["config_json"]), settings):
        if _binding(connection, config) != expected:
            raise SyncError("configuration")
    if not settings.get("settingNewFriend"):
        raise _Paused()


class _TaskBot(FeishuBot):
    """每个实际 HTTP 请求单独持活动锁，分页、退避和本地计算不占锁。"""
    def __init__(self, app_id: str, secret: str, db: Database, row: dict, transport: FeishuBot):
        super().__init__(app_id, secret)
        self.db, self.row, self.transport = db, row, transport

    def _raw(self, method: str, path: str, payload: dict | None = None, token: str = "") -> dict:
        with active_work() as admitted:
            if not admitted:
                raise _LostClaim()
            with self.db.connection() as connection:
                _current(connection, self.row)
            return self.transport._raw(method, path, payload, token)


def _text_cell(value: Any) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(part, dict) and isinstance(part.get("text"), str) for part in value):
        return "".join(part["text"] for part in value)
    return None


def _select_cell(value: Any) -> list[str] | None:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and len(value) <= 1 and all(isinstance(item, str) for item in value):
        return value
    return None


def _date_cell(value: Any) -> str | None:
    try:
        if isinstance(value, bool):
            return None
        return datetime.fromtimestamp(int(value) / 1000, BEIJING).date().isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        return None


class NewFriendTableClient:
    """只访问批准的客户表及六个业务列，可选写入已核验的原始昵称列。"""
    def __init__(self, bot: FeishuBot, binding: dict, *, include_nickname: bool = False):
        self.bot, self.binding = bot, binding
        self.fields = WRITABLE_FIELDS + ((NICKNAME_FIELD,) if include_nickname else ())
        self._schema_checked = False
        self.base_token = ""

    def prepare(self) -> None:
        if self._schema_checked:
            return
        url = self.binding["table_url"]
        # 源工程已确认这个精确节点和数据表对应同一客户表，直接用真实 Base，
        # 不额外要求机器人拥有知识库查询权限；其他节点仍须解析并核对目标。
        if parse_bitable_url(url) == ("wiki", "Gdxkwmf7FiB6vCkrkkpcMJr8nvc", TABLE_ID):
            base, table = BASE_TOKEN, TABLE_ID
        else:
            base, table = self.bot.resolve_bitable_url(url)
        if (base, table) != (BASE_TOKEN, TABLE_ID):
            raise SyncError("target")
        try:
            columns = self.bot.table_field_details(base, table)
        except FeishuPaginationError:
            raise SyncError("schema") from None
        required = {}
        for column in columns:
            name = column.get("field_name")
            if name not in self.fields:
                continue
            if (name in required or type(column.get("type")) is not int
                    or column["type"] != FIELD_TYPES[name] or not _identifier(column.get("field_id"))):
                raise SyncError("nickname_schema" if name == NICKNAME_FIELD else "schema")
            if name in FIXED_SELECTS:
                options = column.get("property", {}).get("options") if isinstance(column.get("property"), dict) else None
                if not isinstance(options, list):
                    raise SyncError("schema")
                names = [option.get("name") if isinstance(option, dict) else None for option in options]
                if names.count(FIXED_SELECTS[name]) != 1:
                    raise SyncError("schema")
            required[name] = column["field_id"]
        if (not set(WRITABLE_FIELDS).issubset(required)
                or len({required[name] for name in WRITABLE_FIELDS}) != len(WRITABLE_FIELDS)):
            raise SyncError("schema")
        if NICKNAME_FIELD in self.fields and (NICKNAME_FIELD not in required
                or required[NICKNAME_FIELD] in {required[name] for name in WRITABLE_FIELDS}):
            raise SyncError("nickname_schema")
        self.base_token, self._schema_checked = base, True

    def find(self, key: str) -> dict | None:
        if not _customer_key(key):
            raise SyncError("invalid_fields")
        self.prepare()
        records = self.bot.search_records_exact(self.base_token, TABLE_ID, "客户Key", key, list(self.fields))
        if len(records) > 1:
            raise SyncError("duplicate_customer_key")
        if not records:
            return None
        record = records[0]
        fields = record.get("fields")
        if (not _record_id(record.get("record_id")) or not isinstance(fields, dict)
                or _text_cell(fields.get("客户Key")) != key):
            raise SyncError("invalid_response")
        return record

    @staticmethod
    def matches(actual: dict, desired: dict) -> bool:
        for name, value in desired.items():
            normalize = _date_cell if name == "建联日" else _select_cell if name in FIXED_SELECTS else _text_cell
            expected = normalize(value)
            if expected is None or normalize(actual.get(name)) != expected:
                return False
        return bool(desired)

    def write(self, fields: dict, record_id: str = "") -> str:
        base_fields = set(fields) - {NICKNAME_FIELD}
        if (not self._schema_checked or base_fields not in (set(WRITABLE_FIELDS[:3]), set(WRITABLE_FIELDS))
                or not set(fields).issubset(self.fields)
                or not _customer_key(fields.get("客户Key"))
                or any(fields.get(name) != value for name, value in FIXED_SELECTS.items() if name in fields)
                or type(fields.get("建联日")) is not int
                or ("群id" in fields and not _group_id(fields["群id"]))
                or (NICKNAME_FIELD in fields and (not isinstance(fields[NICKNAME_FIELD], str)
                    or not valid_peer_name(fields[NICKNAME_FIELD], fields["客户Key"])))
                or (record_id and not _record_id(record_id))):
            raise SyncError("invalid_fields")
        if record_id:
            self.bot.update_record(self.base_token, TABLE_ID, record_id, fields)
            return record_id
        return self.bot.create_record(self.base_token, TABLE_ID, fields)


def _claim(db: Database, now: float) -> dict | None:
    with active_work() as admitted:
        if not admitted:
            return None
        with db.transaction() as connection:
            row = connection.execute(
                "SELECT o.* FROM new_friend_table_outbox o WHERE o.status IN ('pending','waiting_confirmation') "
                "AND o.claim_token='' AND o.next_attempt_at<=? AND NOT EXISTS ("
                "SELECT 1 FROM new_friend_table_outbox earlier WHERE earlier.target_key=o.target_key "
                "AND earlier.peer_id=o.peer_id AND earlier.id<o.id "
                "AND earlier.status NOT IN ('synced','cancelled','failed')) ORDER BY o.id LIMIT 1", (now,)).fetchone()
            if row is None:
                return None
            item = dict(row)
            token = uuid.uuid4().hex
            status = "waiting_confirmation" if item["status"] == "waiting_confirmation" else "processing"
            connection.execute("UPDATE new_friend_table_outbox SET status=?,claim_token=?,updated_at=? WHERE id=?",
                               (status, token, now, item["id"]))
            item.update(status=status, claim_token=token)
            return item


def _finish(db: Database, row: dict, status: str, now: float, *, record_id: str = "", error: str = "", delay: float = 0) -> None:
    with active_work() as admitted:
        if not admitted:
            return
        with db.connection() as connection:
            changed = connection.execute(
                "UPDATE new_friend_table_outbox SET status=CASE WHEN status='needs_review' THEN status ELSE ? END,"
                "record_id=CASE WHEN ?<>'' THEN ? ELSE record_id END,"
                "last_error=CASE WHEN status='needs_review' THEN last_error ELSE ? END,"
                "attempts=attempts+1,next_attempt_at=?,claim_token='',updated_at=? WHERE id=? AND claim_token=?",
                (status, record_id, record_id, ERRORS.get(error, ""), now + delay, now, row["id"], row["claim_token"]))
            if changed.rowcount == 1 and row["event_seq"] == 1 and status == "failed":
                # 两次 UPDATE 在同连接事务内，仅本次领取落库成功且最终 failed 才传播。
                connection.execute(
                    "UPDATE new_friend_table_outbox SET status='failed',last_error=?,updated_at=? "
                    "WHERE session_key=? AND source_created_at=? AND event_seq=2 AND status='pending' "
                    "AND EXISTS (SELECT 1 FROM new_friend_table_outbox WHERE id=? AND status='failed')",
                    (ERRORS.get(error, ""), now, row["session_key"], row["source_created_at"], row["id"]))


def _defer_paused(db: Database, row: dict, now: float) -> None:
    with active_work() as admitted:
        if not admitted:
            return
        with db.connection() as connection:
            connection.execute(
                "UPDATE new_friend_table_outbox SET status=CASE WHEN status='needs_review' THEN status ELSE ? END,"
                "last_error=CASE WHEN status='needs_review' THEN last_error ELSE ? END,"
                "next_attempt_at=?,claim_token='',updated_at=? WHERE id=? AND claim_token=?",
                ("waiting_confirmation" if row["status"] == "waiting_confirmation" else "pending",
                 ERRORS["paused"], now + 30, now, row["id"], row["claim_token"]))


def _read_nickname(db: Database, row: dict, lookup: Callable[[dict, str], str]) -> str:
    with active_work() as admitted:
        if not admitted:
            raise _LostClaim()
        with db.connection() as connection:
            _current(connection, row)
            account = connection.execute(
                "SELECT id,node_ip,client_id,http_port,user_id,username FROM accounts WHERE id=?",
                (row["account_id"],)).fetchone()
        if account is None:
            return ""
        account = dict(account)
        try:
            name = lookup(account, row["peer_id"])
        except Exception:
            # 昵称查询失败不阻塞建联、建群和通知；群阶段仍可重新查询。
            logger.info("新好友原始昵称查询失败，本阶段继续同步已有字段 account=%s", row["account_id"], exc_info=True)
            name = ""
        with db.connection() as connection:
            _current(connection, row)
            current = connection.execute(
                "SELECT id,node_ip,client_id,http_port,user_id,username FROM accounts WHERE id=?",
                (row["account_id"],)).fetchone()
        if current is None or dict(current) != account or not isinstance(name, str):
            return ""
        return valid_peer_name(name, row["peer_id"], account["user_id"] or "", account["username"] or "")


def _begin_write(db: Database, row: dict, record_id: str, now: float, *, fields: dict | None = None) -> None:
    fields_json = row["fields_json"] if fields is None else json.dumps(fields, ensure_ascii=False)
    with db.transaction() as connection:
        _current(connection, row)
        changed = connection.execute(
            "UPDATE new_friend_table_outbox SET status='sending',record_id=?,fields_json=?,attempts=0,updated_at=? "
            "WHERE id=? AND claim_token=? AND status='processing'",
            (record_id, fields_json, now, row["id"], row["claim_token"]))
        if not changed.rowcount:
            raise _LostClaim()
    row["fields_json"] = fields_json


def process_once(db: Database, secrets, *, now: float | None = None,
                 bot_factory: Callable[[str, str], FeishuBot] = FeishuBot,
                 nickname_lookup: Callable[[dict, str], str] | None = None) -> bool:
    """处理一条任务；可注入离线机器人和昵称查询，所有请求均校验活动权与绑定。"""
    now = time.time() if now is None else now
    row = _claim(db, now)
    if row is None:
        return False
    uncertain = row["status"] == "waiting_confirmation"
    try:
        with active_work() as admitted:
            if not admitted:
                raise _LostClaim()
            with db.connection() as connection:
                _current(connection, row)
            binding = _json_object(row["binding_json"])
            secret = secrets.get(f"asset:{binding['bot_asset_id']}")
            if not secret:
                raise SyncError("configuration")
        transport = bot_factory(binding["bot_app_id"], secret)
        bot = _TaskBot(binding["bot_app_id"], secret, db, row, transport)
        desired = _json_object(row["fields_json"])
        if not uncertain and NICKNAME_FIELD not in desired:
            nickname = _read_nickname(db, row, nickname_lookup or wecom.read_peer_nickname)
            if nickname:
                desired[NICKNAME_FIELD] = nickname
        client = NewFriendTableClient(bot, binding, include_nickname=NICKNAME_FIELD in desired)
        existing = client.find(row["peer_id"])
        if existing is not None and (not uncertain or not row["record_id"] or existing["record_id"] == row["record_id"]) \
                and client.matches(existing["fields"], desired):
            _finish(db, row, "synced", now, record_id=existing["record_id"])
            return True
        if uncertain:
            review = row["attempts"] + 1 >= CONFIRM_ATTEMPTS
            _finish(db, row, "needs_review" if review else "waiting_confirmation", now,
                    error="confirmation_required" if review else "write_outcome_unknown", delay=60)
            return True
        record_id = existing["record_id"] if existing else ""
        # 显式预取令牌：令牌失败尚未提交业务写入，可以安全退避。
        bot.token()
        with active_work() as admitted:
            if not admitted:
                raise _LostClaim()
            _begin_write(db, row, record_id, now, fields=desired)
            uncertain = True
            result_id = client.write(desired, record_id)
            _finish(db, row, "synced", now, record_id=result_id)
    except _LostClaim:
        # 新活动后端的 recover 负责重领；旧执行者不得再修改任务。
        pass
    except _Paused:
        _defer_paused(db, row, now)
    except SyncError as exc:
        # 这些错误均在真正调用写入之前抛出；旧的未知写入仍必须人工核对。
        was_uncertain = row["status"] == "waiting_confirmation"
        _finish(db, row, "needs_review" if was_uncertain else "cancelled" if exc.code == "configuration" else "failed",
                now, error="confirmation_required" if was_uncertain else exc.code)
    except FeishuPaginationError:
        _finish(db, row, "needs_review" if uncertain else "failed", now,
                error="confirmation_required" if uncertain else "duplicate_customer_key")
    except Exception:
        if uncertain:
            review = row["status"] == "waiting_confirmation" and row["attempts"] + 1 >= CONFIRM_ATTEMPTS
            _finish(db, row, "needs_review" if review else "waiting_confirmation", now,
                    error="confirmation_required" if review else "write_outcome_unknown", delay=60)
        else:
            _finish(db, row, "pending", now, error="request_failed", delay=min(600, 30 * 2 ** min(row["attempts"], 5)))
    finally:
        # 取消时保留领取标记，直到这次请求真正退出，人工核对才可解除屏障。
        with active_work() as admitted:
            if admitted:
                with db.connection() as connection:
                    connection.execute(
                        "UPDATE new_friend_table_outbox SET claim_token='',updated_at=? "
                        "WHERE id=? AND claim_token=? AND status='needs_review'", (now, row["id"], row["claim_token"]))
    return True


def recover(db: Database) -> None:
    """只在取得活动权时恢复；已留提交检查点的任务只能回读，不能重发。"""
    with active_work() as admitted:
        if not admitted:
            return
        with db.connection() as connection:
            connection.execute(
                "UPDATE new_friend_table_outbox SET status=CASE WHEN status='processing' THEN 'pending' "
                "WHEN status='sending' THEN 'waiting_confirmation' ELSE status END,claim_token='',updated_at=? "
                "WHERE status IN ('processing','sending','waiting_confirmation','needs_review')", (time.time(),))


def _run(db: Database, secrets) -> None:
    while True:
        try:
            busy = process_once(db, secrets)
        except Exception:
            logger.exception("新好友客户表后台处理失败，等待下轮恢复")
            busy = False
        time.sleep(0.2 if busy else 2)


_start_lock = threading.Lock()


def on_start(db: Database, secrets) -> None:
    """启动独立后台线程；待机实例不领取、不请求、不改业务数据。"""
    with _start_lock:
        worker = getattr(db, "_new_friend_sync_worker", None)
        if worker is not None and worker.is_alive():
            return
        worker = threading.Thread(target=_run, args=(db, secrets), daemon=True, name="new-friend-table-sync")
        db._new_friend_sync_worker = worker
        worker.start()
