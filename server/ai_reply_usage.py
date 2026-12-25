"""私聊 AI 建议的使用记录、发送进度和 Runtime 反馈队列。

这些接口只登记事实，不发送企微消息；完整发送后按源消息 ID 收起已结算建议。
只有 recover 后台发送反馈；所有业务登记可复用调用者的 Database.transaction。
"""
from __future__ import annotations

import json
import logging
import mimetypes
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from typing import Any

from .conversation_identity import canonical_conversation_type, valid_peer_name
from .db import Database, now_ts
from .runtime_paths import active_task

logger = logging.getLogger("qimu.ai_reply_usage")
HISTORY_LIMIT = 12
FEEDBACK_TIMEOUT = 8
_PROCESS_ID = uuid.uuid4().hex
_worker_lock = threading.Lock()
_worker_paths: set[str] = set()
_recover_lock = threading.Lock()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _decode(value: str | None, default: Any) -> Any:
    return json.loads(value) if value else default


def _record(db: Database, record_id: str, cid: str | None = None) -> dict:
    row = db.query_one("SELECT * FROM ai_reply_records WHERE record_id = ?", (record_id,))
    if row is None or (cid is not None and row["cid"] != cid):
        raise ValueError("建议记录不属于本会话")
    return dict(row)


def _clean(value: Any) -> Any:
    """保留文本和图片引用，不持久化 Runtime 请求中的图片 base64。"""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if "base64" in key.lower() or key.lower() in {"data_url", "image_data", "image_bytes"}:
                result["image_marker"] = "[图片]"
            else:
                result[key] = _clean(item)
        return result
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, str) and value.lstrip().lower().startswith("data:image/"):
        return "[图片]"
    return value


def _context(db: Database, cid: str, items: list[dict]) -> list[dict]:
    result = []
    for item in items:
        saved = _clean(item)
        mid = item.get("message_id")
        if mid:
            row = db.query_one(
                "SELECT image_file FROM messages WHERE conversation_id = ? AND message_id = ?",
                (cid, mid),
            )
            if row and row["image_file"]:
                saved["image_file"] = row["image_file"]
        result.append(saved)
    return result


def _question(message: dict) -> str:
    text = message.get("content") or ""
    if message.get("message_type") == "image" or message.get("image_file"):
        text = (text + "\n" if text else "") + "[图片]"
        if message.get("image_file"):
            text += "\n/media/" + message["image_file"]
    return text or f"[{message.get('message_type') or '消息'}]"


def register(db: Database, conversation_id: str, message_id: str) -> str:
    """从已保存的入站行登记一次；群返回空字符串，不补历史。"""
    with db.transaction():
        old = db.query_one(
            "SELECT record_id FROM ai_reply_records WHERE cid = ? AND source_message_id = ?",
            (conversation_id, message_id),
        )
        if old:
            return old["record_id"]
        conversation = db.query_one(
            "SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,))
        if conversation is None:
            raise ValueError("会话不存在")
        real_id = conversation["wecom_conversation_id"] or conversation_id
        if real_id.startswith("R:") or canonical_conversation_type(
                conversation["conversation_type"], real_id) != "private":
            return ""
        row = db.query_one(
            "SELECT * FROM messages WHERE conversation_id = ? AND message_id = ? AND direction = 'in'",
            (conversation_id, message_id),
        )
        if row is None:
            raise ValueError("入站消息尚未保存")
        message = dict(row)
        account = db.query_one("SELECT user_id, username FROM accounts WHERE id = ?",
                               (message["account_id"],))
        self_id = account["user_id"] if account else ""
        self_name = account["username"] if account else ""
        customer_id = message["sender_id"] or ""
        nickname = valid_peer_name(conversation["display_name"], customer_id, self_id,
                                   self_name, real_id) or valid_peer_name(
                                       message["sender_name"], customer_id, self_id, self_name, real_id)
        history = list(reversed(db.query_all(
            "SELECT message_id, sender_id, sender_name, direction, message_type, content, "
            "send_time, received_at, image_file FROM messages WHERE conversation_id = ? "
            "AND id < ? AND direction IN ('in','out') AND COALESCE(message_type,'') != 'system' "
            "ORDER BY id DESC LIMIT ?", (conversation_id, message["id"], HISTORY_LIMIT))))
        record_id = "reply-" + uuid.uuid5(
            uuid.NAMESPACE_URL, _json([conversation_id, message_id])).hex
        newer = db.query_one("SELECT 1 FROM ai_reply_records WHERE cid = ? AND row_id > ? LIMIT 1",
                             (conversation_id, message["id"]))
        db.execute(
            "INSERT INTO ai_reply_records (record_id,account_id,cid,source_message_id,row_id,created_at,"
            "registered_at,customer_id,nickname,question,context,event_id,superseded) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (record_id, str(message["account_id"] or ""), conversation_id, message_id, message["id"],
             message["send_time"] or message["received_at"], now_ts(), customer_id, nickname,
             _question(message), _json(_context(db, conversation_id, [dict(item) for item in history])),
             "event-" + uuid.uuid5(uuid.NAMESPACE_URL, f"{conversation_id}|{message_id}").hex, bool(newer)),
        )
        previous = db.query_all("SELECT record_id,status FROM ai_reply_records WHERE cid = ? AND row_id < ?",
                                (conversation_id, message["id"]))
        db.execute("UPDATE ai_reply_records SET superseded = 1 WHERE cid = ? AND row_id < ?",
                   (conversation_id, message["id"]))
        for item in previous:
            if item["status"] == "ready":
                _unused(db, item["record_id"], "superseded")
        db.execute(
            "UPDATE ai_reply_records SET status = 'not_generated',generated_at = ?,"
            "error = '被后续消息替代，尚未请求AI' WHERE cid = ? AND row_id < ? "
            "AND status = 'generating' AND request_captured = 0", (now_ts(), conversation_id, message["id"]))
        return record_id


def capture_request(db: Database, cid: str, mid: str, request_body: dict, base_url: str) -> str:
    """冻结实际 recent_messages、Runtime 身份及反馈地址；重复 prepare 不改第一次快照。"""
    with db.transaction():
        record_id = register(db, cid, mid)
        if not record_id:
            return ""
        record = _record(db, record_id)
        if record["request_captured"]:
            return record_id
        conversation = request_body.get("conversation") or {}
        current = request_body.get("current_message") or {}
        scope = {name: str(conversation.get(name) or "")
                 for name in ("account_id", "binding_id", "conversation_id")}
        scope["event_id"] = str(current.get("event_id") or record["event_id"])
        scope["conversation_type"] = "real"
        source = db.query_one("SELECT * FROM messages WHERE conversation_id = ? AND message_id = ?", (cid, mid))
        db.execute(
            "UPDATE ai_reply_records SET context = ?,runtime_scope = ?,runtime_url = ?,event_id = ?,question = ?,"
            "request_captured = 1 WHERE record_id = ?",
            (_json(_context(db, cid, request_body.get("recent_messages") or [])), _json(scope),
             base_url.rstrip("/"), scope["event_id"], _question(dict(source)), record_id),
        )
        return record_id


def generated(db: Database, cid: str, mid: str, result: dict, images: list[str]) -> str:
    """保存迟到结果但不改变当前 UI，未生成可用建议时记 not_generated。"""
    with db.transaction():
        record_id = register(db, cid, mid)
        if not record_id:
            return ""
        record = _record(db, record_id)
        if record["generated_at"] is not None:
            return record_id
        original = result.get("reply") or ""
        conversation = db.query_one(
            "SELECT suggestion_message_id FROM conversations WHERE conversation_id = ?", (cid,))
        current = conversation["suggestion_message_id"] if conversation else ""
        superseded = bool(record["superseded"] or (current and current != mid))
        usable = result.get("final_action", result.get("action")) not in {"transfer", "reject"} and bool(
            original.strip() or images)
        status = "ready" if usable else "not_generated"
        has_actual = db.query_one(
            "SELECT 1 FROM ai_reply_outbound b LEFT JOIN ai_reply_operations o ON o.operation_id = b.operation_id "
            "WHERE b.cid = ? AND (b.record_id = ? OR (b.inbound_row_id >= ? AND b.after_row_id < ?)) "
            "AND (b.operation_id = '' OR o.state = 'sent') LIMIT 1",
            (cid, record_id, record["row_id"], record["row_id"]))
        interrupted_source = db.query_one(
            "SELECT 1 FROM ai_reply_operations WHERE record_id = ? AND state IN ('failed','partial','unknown') LIMIT 1",
            (record_id,))
        if usable:
            if interrupted_source:
                status = ""
            elif superseded or has_actual:
                status = "unused"
        db.execute(
            "UPDATE ai_reply_records SET original_text = ?,original_images = ?,original_mentions = ?,"
            "original_complete = ?,trace_id = ?,status = ?,generated_at = ?,superseded = ?,error = '' "
            "WHERE record_id = ?",
            (original, _json(images), _json(result.get("mentions") or []),
             len(images) == len(result.get("reply_images") or []), result.get("trace_id") or "", status,
             now_ts(), superseded, record_id),
        )
        _queue(db, record_id, "received", "received", "pending")
        if status == "unused":
            _queue(db, record_id, "decision:late", "decision", "rejected")
        # 客服可能在模型返回前已发送；此时只回传真实结果，不倒推为采用。
        _flush_results(db, record_id)
        return record_id


def failed(db: Database, cid: str, mid: str, error: str) -> None:
    with db.transaction():
        record_id = register(db, cid, mid)
        if not record_id:
            return
        record = _record(db, record_id)
        if record["generated_at"] is not None:
            return
        db.execute(
            "UPDATE ai_reply_records SET status = 'not_generated',original_text = '',original_images = '[]',"
            "generated_at = ?,error = ? WHERE record_id = ?", (now_ts(), str(error), record_id))
        # 没有 trace 的生成失败不伪造 rejected 反馈；实际已发部分保持原样。
        _flush_results(db, record_id)


def _flush_results(db: Database, record_id: str) -> None:
    for op in db.query_all(
            "SELECT operation_id FROM ai_reply_operations WHERE target_record_id = ? "
            "AND finished_at IS NOT NULL ORDER BY created_at,operation_id", (record_id,)):
        _send_feedback(db, _required_operation(db, op["operation_id"]))
    for part in db.query_all("SELECT * FROM ai_reply_outbound WHERE record_id = ? ORDER BY id", (record_id,)):
        if part["operation_id"]:
            _echo_feedback(db, dict(part))
        else:
            _manual_feedback(db, dict(part))


def action(db: Database, cid: str, record_id: str, action: str) -> None:
    with db.transaction():
        record = _record(db, record_id, cid)
        column = {"shown": "shown_at", "fill": "filled_at", "edit": "edited_at"}.get(action)
        if column:
            db.execute(f"UPDATE ai_reply_records SET {column} = COALESCE({column},?) WHERE record_id = ?",
                       (now_ts(), record_id))
        elif action == "dismiss":
            if record["status"] == "ready":
                _unused(db, record_id, "dismiss")
        else:
            raise ValueError("未知建议操作")


def operation(db: Database, operation_id: str) -> dict | None:
    """所有操作读取共用的 JSON 解码形状；sent_text 始终为 bool。"""
    row = db.query_one("SELECT * FROM ai_reply_operations WHERE operation_id = ?", (operation_id,))
    if row is None:
        return None
    item = dict(row)
    for name in ("files", "mentions", "sent_files", "message_ids"):
        item[name] = _decode(item[name], [])
    item["sent_text"] = bool(item["sent_text"])
    return item


def _required_operation(db: Database, operation_id: str) -> dict:
    item = operation(db, operation_id)
    if item is None:
        raise ValueError("发送操作不存在")
    return item


def _boundary(db: Database, cid: str, *, before_row: int | None = None,
              sent_at: int | None = None) -> tuple[int, int]:
    sql = ("SELECT MAX(id) AS row_id FROM messages WHERE conversation_id = ? AND direction = 'in' "
           "AND COALESCE(message_type,'') != 'system'")
    params: list[Any] = [cid]
    if before_row is not None:
        sql += " AND id < ?"
        params.append(before_row)
    if sent_at is not None:
        sql += " AND COALESCE(NULLIF(send_time,0),received_at) <= ?"
        params.append(sent_at)
    inbound = db.query_one(sql, tuple(params))["row_id"] or 0
    sql = ("SELECT MAX(b.inbound_row_id) AS row_id FROM ai_reply_outbound b "
           "LEFT JOIN ai_reply_operations o ON o.operation_id = b.operation_id "
           "WHERE b.cid = ? AND b.inbound_row_id <= ? AND (b.operation_id = '' OR o.state = 'sent')")
    params = [cid, inbound]
    if before_row is not None:
        sql += " AND b.message_row_id < ?"
        params.append(before_row)
    answered = db.query_one(sql, tuple(params))["row_id"] or 0
    return inbound, answered


def begin_send(db: Database, cid: str, operation_id: str, record_id: str | None,
               text: str, files: list[str], mentions: list[str]) -> dict:
    """登记一次发送计划并冻结入站边界；只有明确失败且无成功部分可重试同一操作。"""
    if not operation_id or not operation_id.strip():
        raise ValueError("发送操作 ID 不能为空")
    with db.transaction():
        conversation = db.query_one("SELECT account_id FROM conversations WHERE conversation_id = ?", (cid,))
        if conversation is None:
            raise ValueError("会话不存在")
        if record_id:
            _record(db, record_id, cid)
        existing = operation(db, operation_id)
        if existing:
            if existing["cid"] != cid:
                raise ValueError("发送操作不属于本会话")
            if (existing["record_id"] != (record_id or "") or existing["text"] != text
                    or existing["files"] != files or existing["mentions"] != mentions):
                raise ValueError("发送操作 ID 已用于另一发送计划")
            if existing["state"] == "failed" and not (
                    existing["sent_text"] or existing["sent_files"] or existing["message_ids"]):
                db.execute("UPDATE ai_reply_operations SET state = 'new',error = '',finished_at = NULL,updated_at = ? "
                           "WHERE operation_id = ?", (now_ts(), operation_id))
            return _required_operation(db, operation_id)
        if not text.strip() and not files and not mentions:
            raise ValueError("发送内容不能为空")
        inbound, answered = _boundary(db, cid)
        target = db.query_one(
            "SELECT record_id FROM ai_reply_records WHERE cid = ? AND row_id <= ? AND (row_id > ? OR row_id = ?) "
            "ORDER BY row_id DESC LIMIT 1", (cid, inbound, answered, inbound))
        db.execute(
            "INSERT INTO ai_reply_operations (operation_id,account_id,cid,record_id,target_record_id,inbound_row_id,"
            "after_row_id,text,files,mentions,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (operation_id, str(conversation["account_id"] or ""), cid, record_id or "",
             record_id or (target["record_id"] if target else ""), inbound, answered, text, _json(files),
             _json(mentions), now_ts(), now_ts()))
        return _required_operation(db, operation_id)


def start_send(db: Database, operation_id: str) -> dict:
    """首次实际外发前调用；重复调用返回现有进度，不重置 sending。"""
    with db.transaction():
        op = _required_operation(db, operation_id)
        if op["state"] == "new":
            workspace = db.query_one("SELECT workspace_id FROM workspace_accounts WHERE account_id = ?",
                                     (op["account_id"],))
            candidate = op["record_id"] or op["target_record_id"]
            record = db.query_one("SELECT generated_at,status,original_text,original_images FROM ai_reply_records "
                                  "WHERE record_id = ? AND cid = ?", (candidate, op["cid"])) if candidate else None
            available = bool(record and record["generated_at"] is not None
                             and record["status"] != "not_generated"
                             and (record["original_text"].strip() or _decode(record["original_images"], [])))
            # 在真正外发前冻结资格，不能按最终生成时间补算；同秒到达的结果也以事务先后为准。
            db.execute(
                "UPDATE ai_reply_operations SET state = 'sending',owner = ?,attempts = attempts + 1,updated_at = ?,"
                "workspace_id = ?,ai_available_at_send = ?,ai_record_id = ?,adoption_status = '' "
                "WHERE operation_id = ?", (_PROCESS_ID, now_ts(), workspace["workspace_id"] if workspace else 0,
                                            int(available), candidate if record else "", operation_id))
        return _required_operation(db, operation_id)


def _find_part(db: Database, cid: str, mid: str, row_id: int | None = None) -> dict | None:
    row = db.query_one(
        "SELECT * FROM ai_reply_outbound WHERE cid = ? AND "
        "(message_id = ? OR local_message_id = ? OR echo_message_id = ? OR message_row_id = ?)",
        (cid, mid, mid, mid, row_id))
    return dict(row) if row else None


def _refresh_actual(db: Database, record_id: str) -> None:
    if not record_id:
        return
    parts = db.query_all("SELECT text,image_file FROM ai_reply_outbound WHERE record_id = ? ORDER BY id", (record_id,))
    db.execute("UPDATE ai_reply_records SET actual_text = ?,actual_images = ? WHERE record_id = ?",
               ("\n".join(part["text"] for part in parts if part["text"]),
                _json([part["image_file"] for part in parts if part["image_file"]]), record_id))


def sent_part(db: Database, operation_id: str, message_id: str, *, text: str = '', image_file: str = '') -> None:
    """一次通道 API 成功后立即记录；本函数不宣称整体采用或企微回显确认。"""
    with db.transaction():
        op = _required_operation(db, operation_id)
        saved = db.query_one("SELECT * FROM messages WHERE conversation_id = ? AND message_id = ?",
                             (op["cid"], message_id))
        row_id = saved["id"] if saved else None
        part = _find_part(db, op["cid"], message_id, row_id)
        if part:
            if part["operation_id"] != operation_id:
                raise ValueError("这条外发消息已关联其它发送操作")
            return
        if op["state"] not in {"new", "sending"}:
            raise ValueError("发送操作已结束，不能追加成功步骤")
        if not message_id or (not text and not image_file):
            raise ValueError("成功步骤需要消息 ID 和正文或图片")
        if saved and (saved["direction"] != "out" or saved["account_id"] != op["account_id"]):
            raise ValueError("成功步骤必须属于本会话的外发消息")
        if op["sent_text"] and not image_file:
            raise ValueError("文字步骤已经登记")
        sent_files = [*op["sent_files"], image_file] if image_file else op["sent_files"]
        db.execute(
            "INSERT INTO ai_reply_outbound (cid,record_id,operation_id,message_id,message_row_id,local_message_id,"
            "inbound_row_id,after_row_id,text,image_file,message_type,mentions,send_time,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (op["cid"], op["target_record_id"], operation_id, message_id, row_id, message_id,
             op["inbound_row_id"], op["after_row_id"], text, image_file,
             (saved["message_type"] if saved else None) or ("image" if image_file else "text"),
             _json(op["mentions"]), (saved["send_time"] if saved else None) or now_ts(), now_ts()))
        db.execute(
            "UPDATE ai_reply_operations SET state = 'sending',owner = ?,sent_text = ?,sent_files = ?,"
            "message_ids = ?,updated_at = ? WHERE operation_id = ?",
            (_PROCESS_ID, op["sent_text"] or bool(text), _json(sent_files),
             _json([*op["message_ids"], message_id]), now_ts(), operation_id))
        _refresh_actual(db, op["target_record_id"])


def _normalized(text: str) -> str:
    return text.replace("\r\n", "\n").strip()


def _reply_adoption(db: Database, op: dict, record: dict) -> str:
    parts = db.query_all("SELECT text FROM ai_reply_outbound WHERE operation_id = ? ORDER BY id",
                         (op["operation_id"],))
    actual = "\n".join(part["text"] for part in parts if part["text"])
    direct = (bool(record["original_complete"]) and
              _normalized(actual) == _normalized(record["original_text"]) and
              op["sent_files"] == _decode(record["original_images"], []) and
              op["mentions"] == _decode(record["original_mentions"], []))
    return "direct" if direct else "modified"


def _settle_scope(db: Database, cid: str, after: int, inbound: int, *, exclude: str = '', reason: str) -> None:
    for row in db.query_all(
            "SELECT record_id FROM ai_reply_records WHERE cid = ? AND row_id > ? AND row_id <= ? "
            "AND status = 'ready' AND record_id != ?", (cid, after, inbound, exclude)):
        _unused(db, row["record_id"], reason)


def finish_send(db: Database, operation_id: str, *, error: str = '', uncertain: bool = False) -> None:
    with db.transaction():
        op = _required_operation(db, operation_id)
        if op["finished_at"] is not None:
            return
        progress = bool(op["sent_text"] or op["sent_files"] or op["message_ids"])
        complete = (not op["text"].strip() or op["sent_text"]) and op["sent_files"] == op["files"]
        if not error and not complete:
            error = "发送步骤尚未全部确认"
        state = "sent" if not error else ("partial" if progress else ("unknown" if uncertain else "failed"))
        adoption = ""
        if state == "sent" and op["ai_record_id"]:
            record = db.query_one("SELECT status,generated_at FROM ai_reply_records WHERE record_id=? AND cid=?",
                                  (op["ai_record_id"], op["cid"]))
            if not op["ai_available_at_send"]:
                # 有本轮 AI 记录但完整回复发送前没有可用建议，计入“未生成”。
                adoption = "not_generated"
            elif op["record_id"] == op["ai_record_id"] and record:
                adoption = _reply_adoption(db, op, _record(db, op["ai_record_id"], op["cid"]))
            else:
                adoption = "unused"
        db.execute("UPDATE ai_reply_operations SET state = ?,error = ?,finished_at = ?,updated_at = ?,"
                   "adoption_status = ? WHERE operation_id = ?",
                   (state, str(error), now_ts(), now_ts(), adoption, operation_id))
        if op["record_id"]:
            record = _record(db, op["record_id"], op["cid"])
            if not record["adopted_operation_id"] and record["status"] != "not_generated":
                if state == "sent" and record["generated_at"] is not None:
                    db.execute("UPDATE ai_reply_records SET status = ?,adopted_operation_id = ? WHERE record_id = ?",
                               (_reply_adoption(db, op, record), operation_id, record["record_id"]))
                elif state != "sent":
                    db.execute("UPDATE ai_reply_records SET status = '' WHERE record_id = ?", (record["record_id"],))
        if state == "sent":
            _settle_scope(db, op["cid"], op["after_row_id"], op["inbound_row_id"],
                          exclude=op["record_id"], reason="send:" + operation_id)
            db.execute(
                "UPDATE conversations SET suggestion_status = 'dismissed' WHERE conversation_id = ? "
                "AND suggestion_message_id IN (SELECT source_message_id FROM ai_reply_records WHERE cid = ? "
                "AND status IN ('direct','modified','unused') AND (record_id = ? OR (row_id > ? AND row_id <= ?)))",
                (op["cid"], op["cid"], op["record_id"], op["after_row_id"], op["inbound_row_id"]))
        _send_feedback(db, _required_operation(db, operation_id), uncertain=uncertain)


def _unused(db: Database, record_id: str, reason: str) -> None:
    db.execute("UPDATE ai_reply_records SET status = 'unused' WHERE record_id = ? AND status = 'ready'", (record_id,))
    record = _record(db, record_id)
    if record["status"] == "unused":
        db.execute("UPDATE conversations SET suggestion_status = 'dismissed' WHERE conversation_id = ? "
                   "AND suggestion_message_id = ? AND suggestion_status = 'ready'",
                   (record["cid"], record["source_message_id"]))
        _queue(db, record_id, "decision:" + reason, "decision", "rejected")


def _alias_part(db: Database, part: dict, message: dict) -> None:
    """工作台 out- ID 被实际回调替换时，仅更新关联，不再追加 actual。"""
    mid = message["message_id"]
    image = (part["image_file"] if part["operation_id"] else message.get("image_file")) or part["image_file"]
    is_echo = not mid.startswith("out-") and bool(part["operation_id"])
    db.execute("UPDATE ai_reply_outbound SET message_id = ?,message_row_id = ?,echo_message_id = ?,image_file = ? "
               "WHERE id = ?", (mid, message["id"], mid if is_echo else part["echo_message_id"], image, part["id"]))
    if part["operation_id"]:
        op = _required_operation(db, part["operation_id"])
        mids = [mid if old in {part["message_id"], part["local_message_id"]} else old for old in op["message_ids"]]
        db.execute("UPDATE ai_reply_operations SET message_ids = ? WHERE operation_id = ?", (_json(mids), op["operation_id"]))
    _refresh_actual(db, part["record_id"])
    if is_echo:
        _echo_feedback(db, _find_part(db, part["cid"], mid, message["id"]))


def _echo_feedback(db: Database, part: dict) -> None:
    if not part["operation_id"] or not part["echo_message_id"] or not part["record_id"]:
        return
    op = _required_operation(db, part["operation_id"])
    record = _record(db, part["record_id"])
    if record["adopted_operation_id"] and record["adopted_operation_id"] != op["operation_id"]:
        return
    adoption = {"direct": "approved_unchanged", "modified": "approved_edited"}.get(record["status"], "pending")
    if not op["record_id"] or not record["trace_id"]:
        adoption = "manual_reply"
    parts = db.query_all("SELECT text FROM ai_reply_outbound WHERE operation_id = ? ORDER BY id", (op["operation_id"],))
    text = "\n".join(item["text"] for item in parts if item["text"])
    _queue(db, part["record_id"], f"echo:{part['id']}:{part['echo_message_id']}", "channel_echo", adoption,
           operation_id=part["operation_id"], send_status="echo_confirmed", text=text,
           files=op["sent_files"], message_ids=[part["echo_message_id"]])


def observe_outbound(db: Database, message: dict) -> None:
    """只接普通人工 out 回调。自动外发的调用方不要调用此接口。"""
    if message.get("direction") != "out":
        return
    with db.transaction():
        cid, mid = message["conversation_id"], message.get("message_id") or ""
        row_id = message.get("row_id") or message.get("message_row_id")
        saved = db.query_one("SELECT * FROM messages WHERE conversation_id = ? AND "
                             "(id = ? OR message_id = ?) ORDER BY id LIMIT 1", (cid, row_id, mid))
        if not saved or saved["direction"] != "out":
            return
        item = dict(saved)
        if message.get("outbound_echo"):
            part = _find_part(db, cid, mid, item["id"])
            if part and mid and not mid.startswith("out-"):
                item["message_id"] = mid
                item["send_time"] = message.get("send_time") or item["send_time"]
                _alias_part(db, part, item)
            return
        mid = item["message_id"]
        part = _find_part(db, cid, mid, item["id"])
        if part:
            _alias_part(db, part, item)
            return
        sent_at = item["send_time"] or item["received_at"]
        # 只对已登记 UI 发送做短时完全相同的回显去重，不推断 modified。
        echoes = db.query_all(
            "SELECT * FROM ai_reply_outbound WHERE cid = ? AND operation_id != '' AND echo_message_id = '' "
            "AND message_type = ? AND text = ? AND ABS(send_time - ?) <= 60 ORDER BY id",
            (cid, item["message_type"] or "text", item["content"] or "", sent_at))
        for echo in echoes:
            if item.get("image_file") and echo["image_file"] != item["image_file"]:
                continue
            _alias_part(db, dict(echo), item)
            return
        inbound, answered = _boundary(db, cid, before_row=item["id"], sent_at=sent_at)
        target = db.query_one(
            "SELECT record_id FROM ai_reply_records WHERE cid = ? AND row_id <= ? AND (row_id > ? OR row_id = ?) "
            "ORDER BY row_id DESC LIMIT 1", (cid, inbound, answered, inbound))
        if not target:
            return
        image = item["image_file"] or ("[图片]" if item["message_type"] == "image" else "")
        db.execute(
            "INSERT INTO ai_reply_outbound (cid,record_id,message_id,message_row_id,inbound_row_id,after_row_id,"
            "text,image_file,message_type,mentions,send_time,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (cid, target["record_id"], mid, item["id"], inbound, answered, item["content"] or "", image,
             item["message_type"] or "text", item["mentions"] or "[]", sent_at, now_ts()))
        _refresh_actual(db, target["record_id"])
        _settle_scope(db, cid, answered, inbound, reason="manual:" + mid)
        part = _find_part(db, cid, mid, item["id"])
        _manual_feedback(db, part)


def _source_instance_id(db: Database) -> str:
    db.execute("INSERT OR IGNORE INTO general_settings(key,value,updated_at) VALUES ('ai_reply_source_instance_id',?,?)",
               (str(uuid.uuid4()), now_ts()))
    return db.query_one("SELECT value FROM general_settings WHERE key = 'ai_reply_source_instance_id'")["value"]


def _attachments(files: list[str]) -> list[dict]:
    result = []
    for file in files[:20]:
        name = file.replace("\\", "/").rsplit("/", 1)[-1].strip().replace(":", "_")
        result.append({"name": name, "content_type": mimetypes.guess_type(name)[0] or "application/octet-stream"})
    return result


def _feedback_url(base_url: str) -> str:
    parsed = urllib.parse.urlsplit(base_url)
    path = parsed.path.rstrip("/")
    for suffix in ("/api/chat", "/api/reply-feedback"):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path + "/api/reply-feedback", "", ""))


def _queue(db: Database, record_id: str, key: str, event_type: str, adoption: str, *,
           operation_id: str = '', send_status: str = 'not_sent', text: str = '',
           files: list[str] | None = None, message_ids: list[str] | None = None, error_code: str = '') -> None:
    record = _record(db, record_id)
    if not record["request_captured"] or not record["runtime_url"]:
        return
    # 尚在生成时不先发无 trace 事件，否则 Runtime 后续无法把同记录绑定到真实 trace。
    if not record["trace_id"] and (adoption != "manual_reply" or record["generated_at"] is None):
        return
    if db.query_one("SELECT 1 FROM ai_reply_feedback_outbox WHERE record_id = ? AND event_key = ?", (record_id, key)):
        return
    scope = _decode(record["runtime_scope"], {})
    if not scope.get("account_id") or not scope.get("conversation_id"):
        return
    sequence = record["feedback_sequence"] + 1
    source_id = _source_instance_id(db)
    feedback_id = "feedback-" + uuid.uuid5(uuid.NAMESPACE_URL, _json([source_id, record_id, key])).hex
    payload = {
        "feedback_id": feedback_id, "source_instance_id": source_id, "reply_record_id": record_id,
        "trace_id": record["trace_id"], "event_id": record["event_id"],
        "account_id": scope["account_id"], "binding_id": scope.get("binding_id") or "public",
        "conversation_id": scope["conversation_id"], "conversation_type": "real",
        "event_type": event_type, "adoption": adoption, "send_status": send_status,
        "final_content": text[:12000], "source_message_ids": [record["source_message_id"]],
        "outbound_message_ids": list(dict.fromkeys(mid for mid in (message_ids or []) if not mid.startswith("out-")))[:100],
        "occurred_at": datetime.fromtimestamp(now_ts(), timezone.utc).isoformat().replace("+00:00", "Z"),
        "sequence": sequence, "operation_id": operation_id or ("suggestion-" + record_id),
        "suggestion_revision": record["trace_id"], "attachments": _attachments(files or []), "error_code": error_code,
    }
    db.execute("INSERT INTO ai_reply_feedback_outbox(feedback_id,record_id,sequence,event_key,runtime_url,payload,created_at) "
               "VALUES (?,?,?,?,?,?,?)", (feedback_id, record_id, sequence, key, _feedback_url(record["runtime_url"]),
                                          _json(payload), now_ts()))
    db.execute("UPDATE ai_reply_records SET feedback_sequence = ? WHERE record_id = ?", (sequence, record_id))


def _send_feedback(db: Database, op: dict, *, uncertain: bool = False) -> None:
    record_id = op["target_record_id"]
    if not record_id:
        return
    record = _record(db, record_id)
    # 同一建议可再次发送，但采用只归属首次完整的源操作。
    if record["adopted_operation_id"] and record["adopted_operation_id"] != op["operation_id"]:
        return
    source_adopted = record["adopted_operation_id"] == op["operation_id"]
    adoption = ({"direct": "approved_unchanged", "modified": "approved_edited"}[record["status"]]
                if source_adopted else ("pending" if op["record_id"] and op["state"] != "sent" else "manual_reply"))
    if not record["trace_id"]:
        adoption = "manual_reply"
    parts = db.query_all("SELECT text FROM ai_reply_outbound WHERE operation_id = ? ORDER BY id", (op["operation_id"],))
    text = "\n".join(part["text"] for part in parts if part["text"])
    status = "api_accepted" if op["state"] == "sent" else op["state"]
    key = f"send:{op['operation_id']}:{op['attempts']}"
    _queue(db, record_id, "decision:" + key, "decision", adoption, operation_id=op["operation_id"],
           text=text, files=op["sent_files"], message_ids=op["message_ids"])
    _queue(db, record_id, "result:" + key, "send_result", adoption, operation_id=op["operation_id"],
           send_status=status, text=text, files=op["sent_files"], message_ids=op["message_ids"],
           error_code=("send_result_unknown" if uncertain or status == "unknown" else "send_failed") if op["error"] else "")


def _manual_feedback(db: Database, part: dict) -> None:
    _queue(db, part["record_id"], "manual:" + str(part["id"]), "send_result", "manual_reply",
           operation_id="manual-" + str(part["id"]), send_status="api_accepted", text=part["text"],
           files=[part["image_file"]] if part["image_file"] and part["image_file"] != "[图片]" else [],
           message_ids=[part["message_id"]])


def _post_feedback(url: str, payload: str) -> None:
    request = urllib.request.Request(url, data=payload.encode("utf-8"), method="POST",
                                     headers={"Content-Type": "application/json; charset=utf-8"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=FEEDBACK_TIMEOUT) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise ValueError("Runtime 未确认接收反馈")


@active_task
def recover(db: Database) -> None:
    """后台扫描：遗留 sending 只标未知；反馈失败有限退避，同记录严格依序。"""
    if not _recover_lock.acquire(blocking=False):
        return
    try:
        for row in db.query_all("SELECT operation_id FROM ai_reply_operations WHERE state = 'sending' AND owner != ?",
                                (_PROCESS_ID,)):
            finish_send(db, row["operation_id"], error="后端切换或退出，发送结果待核对", uncertain=True)
        started = time.monotonic()
        for _ in range(20):
            # 正常时及时清队列，遇到慢请求后让出处理权，红绿切换只需等当前请求结束。
            if time.monotonic() - started >= 1:
                break
            row = db.query_one(
                "SELECT f.* FROM ai_reply_feedback_outbox f WHERE f.state = 'pending' AND f.next_attempt_at <= ? "
                "AND NOT EXISTS (SELECT 1 FROM ai_reply_feedback_outbox earlier WHERE earlier.record_id = f.record_id "
                "AND earlier.sequence < f.sequence AND earlier.state != 'sent') ORDER BY f.created_at,f.sequence LIMIT 1",
                (now_ts(),))
            if not row:
                break
            try:
                _post_feedback(row["runtime_url"], row["payload"])
            except (OSError, ValueError) as exc:
                delay = min(300, 5 * 2 ** min(row["attempts"], 6))
                if isinstance(exc, urllib.error.HTTPError) and exc.code in {400, 409, 422}:
                    delay = 3600
                db.execute("UPDATE ai_reply_feedback_outbox SET attempts = attempts + 1,error = ?,next_attempt_at = ? "
                           "WHERE feedback_id = ?", (str(exc), now_ts() + delay, row["feedback_id"]))
            else:
                db.execute("UPDATE ai_reply_feedback_outbox SET state = 'sent',attempts = attempts + 1,error = '',sent_at = ? "
                           "WHERE feedback_id = ?", (now_ts(), row["feedback_id"]))
    finally:
        _recover_lock.release()


def on_start(db: Database) -> None:
    """每个库启动一个低频守护线程；HTTP 业务接口不会 inline 调用网络。"""
    key = str(db.path.resolve())
    with _worker_lock:
        if key in _worker_paths:
            return
        _worker_paths.add(key)

    def run():
        while True:
            try:
                recover(db)
            except Exception:
                logger.exception("AI 建议反馈队列处理失败")
            threading.Event().wait(5)

    try:
        threading.Thread(target=run, daemon=True, name="ai-reply-feedback").start()
    except BaseException:
        with _worker_lock:
            _worker_paths.discard(key)
        raise
