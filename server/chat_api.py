"""客服页读取的数据：工作台信息、会话、消息和 AI 建议。"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment
from pydantic import BaseModel, StrictBool

from . import ai_reply_usage
from .conversation_identity import (
    canonical_conversation_type, private_sender_name, resolve_private_peer_id,
    valid_peer_name,
)
from .db import now_ts
from .settings import load_settings

router = APIRouter(prefix="/api")


def get_db(request: Request):
    return request.app.state.db


def safe_json_list(value) -> list:
    try:
        result = json.loads(value or "[]")
    except ValueError:
        return []
    return result if isinstance(result, list) else []


BEIJING = timezone(timedelta(hours=8))


def format_time(timestamp: int | None) -> str:
    """时间戳按北京时间显示到分钟。"""
    if not timestamp:
        return ""
    return datetime.fromtimestamp(timestamp, BEIJING).strftime("%Y-%m-%d %H:%M")


def account_settings_column(db) -> str:
    # 待机新版本在正式迁移前仍可读取旧版数据。
    columns = {row["name"] for row in db.query_all("PRAGMA table_info(accounts)")}
    return "a.hide_group_unread" if "hide_group_unread" in columns else "NULL"


def account_alias_column(db) -> str:
    columns = {row["name"] for row in db.query_all("PRAGMA table_info(accounts)")}
    return "a.avatar_alias" if "avatar_alias" in columns else "NULL"


class AccountWorkspace(BaseModel):
    workspaceSlug: str


class GroupUnreadSetting(AccountWorkspace):
    hidden: StrictBool


def require_workspace_account(connection, slug: str, account_id: int):
    found = connection.execute(
        "SELECT a.id FROM accounts a JOIN workspace_accounts wa ON wa.account_id = a.id "
        "JOIN workspaces w ON w.id = wa.workspace_id WHERE a.id = ? AND w.slug = ?",
        (account_id, slug),
    ).fetchone()
    if found is None:
        raise HTTPException(404, "账号不属于当前工作台")


def csv_cell(value) -> str:
    text = "" if value is None else str(value)
    if text.lstrip().startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + text
    return text


def private_history_map(db, account_id: int) -> dict[str, list]:
    """按会话、发送者和昵称聚合入站证据，空昵称及冲突发送者均保留。"""
    history: dict[str, list] = {}
    for row in db.query_all(
            "WITH history AS ("
            "SELECT m.conversation_id, MAX(m.id) AS id, m.sender_id, m.sender_name, "
            "MAX(COALESCE(NULLIF(m.send_time, 0), m.received_at, 0)) AS message_time, "
            "c.wecom_conversation_id FROM conversations c JOIN messages m "
            "ON m.conversation_id = c.conversation_id AND m.account_id = c.account_id "
            "WHERE c.account_id = ? AND (c.conversation_type = 'private' OR "
            "(c.conversation_type = 'customer_service' AND substr(c.wecom_conversation_id, 1, 2) = 'S:')) "
            "AND m.direction = 'in' GROUP BY m.conversation_id, m.sender_id, m.sender_name) "
            "SELECT h.*, MAX(m.id) AS name_id FROM history h JOIN messages m "
            "ON m.conversation_id = h.conversation_id AND m.account_id = ? AND m.direction = 'in' "
            "AND m.sender_id IS h.sender_id AND m.sender_name IS h.sender_name "
            "AND COALESCE(NULLIF(m.send_time, 0), m.received_at, 0) = h.message_time "
            "GROUP BY h.conversation_id, h.sender_id, h.sender_name ORDER BY h.message_time DESC, name_id DESC",
            (str(account_id), str(account_id))):
        # 页面与两种导出统一按消息时间择名，同刻使用该时间对应的最新行号。
        history.setdefault(row["conversation_id"], []).append(row)
    return history


def private_conversation_profile(conversation, messages: list, account_name: str,
                                 self_id: str) -> tuple[str, str, tuple[int, int]]:
    """页面和两种导出共用客户 ID、昵称规则，不从 S: 推测客户身份。"""
    wecom_id = conversation["wecom_conversation_id"]
    peer_id = resolve_private_peer_id(wecom_id, self_id, (row["sender_id"] for row in messages))
    sender_ids = {str(row["sender_id"] or "").strip() for row in messages}
    stored = conversation["display_name"] or ""
    name_to_exclude = "" if peer_id and peer_id == self_id else account_name
    nickname = "" if stored.strip() in sender_ids else valid_peer_name(
        stored, peer_id, self_id, name_to_exclude, wecom_id)
    name_rank = (conversation["last_message_at"] or 0, 0)
    if not nickname and peer_id:
        for message in messages:
            nickname = private_sender_name(str(message["sender_id"] or "").strip(), message["sender_name"],
                                           {peer_id}, self_id, name_to_exclude, wecom_id)
            if nickname:
                name_rank = (message["message_time"], message["name_id"])
                break
    return peer_id, nickname, name_rank


def private_csv_rows(db, account_id: int):
    account = db.query_one(
        "SELECT id, username, corp_name, user_id FROM accounts WHERE id = ?", (str(account_id),))
    if not account:
        return None, None
    account_name = account["username"] or account["corp_name"] or f"账号 {account_id}"
    history = private_history_map(db, account_id)
    rows = db.query_all(
        "SELECT c.conversation_id, c.wecom_conversation_id, c.display_name, c.conversation_type, c.last_message_at, "
        "m.id AS message_row_id, m.message_id, m.direction, m.sender_id, m.sender_name, "
        "m.content, m.message_type, m.send_time, m.received_at, m.image_file, m.mentions "
        "FROM messages m JOIN conversations c ON c.conversation_id = m.conversation_id "
        "AND c.account_id = m.account_id WHERE m.account_id = ? "
        "AND (c.conversation_type = 'private' OR "
        "(c.conversation_type = 'customer_service' AND substr(c.wecom_conversation_id, 1, 2) = 'S:')) "
        "ORDER BY c.last_message_at, m.id", (str(account_id),))
    return account_name, account["user_id"] or "", history, rows


@router.get("/accounts/{account_id}/private-messages/export")
def export_private_messages(account_id: int, workspaceSlug: str, request: Request):
    """导出当前账号全部私聊消息，不受工作台筛选、搜索和分页影响。"""
    db = get_db(request)
    with db.connection() as connection:
        require_workspace_account(connection, workspaceSlug, account_id)
    account_name, self_id, history, rows = private_csv_rows(db, account_id)
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(["账号", "内部会话ID", "企微会话ID", "会话名称", "会话类型", "消息行号",
                     "消息ID", "消息时间", "接收时间", "方向", "发送者ID", "发送者名称",
                     "消息类型", "消息内容", "图片地址", "@成员"])
    profiles = {}
    for row in rows:
        mentions = safe_json_list(row["mentions"])
        cid = row["conversation_id"]
        if cid not in profiles:
            profiles[cid] = private_conversation_profile(row, history.get(cid, []), account_name, self_id)
        peer_id, nickname, _ = profiles[cid]
        display_name = nickname or peer_id or "未知客户"
        image_url = ""
        if row["image_file"]:
            from .main import local_base_url
            image_url = f"{local_base_url()}/media/{quote(row['image_file'])}"
        writer.writerow([csv_cell(account_name), csv_cell(row["conversation_id"]),
                         csv_cell(row["wecom_conversation_id"]), csv_cell(display_name),
                         "私聊", row["message_row_id"], csv_cell(row["message_id"]),
                         csv_cell(format_time(row["send_time"])), csv_cell(format_time(row["received_at"])),
                         {"in": "收到", "out": "发出", "system": "系统提示"}.get(row["direction"], row["direction"]),
                         csv_cell(row["sender_id"]),
                         csv_cell(row["sender_name"]), csv_cell(row["message_type"]),
                         csv_cell(row["content"]),
                         image_url,
                         csv_cell(json.dumps(mentions, ensure_ascii=False))])
    filename = re.sub(r"[^A-Za-z0-9_.-]+", "_", account_name)[:80] or f"account-{account_id}"
    headers = {
        "Content-Disposition": f"attachment; filename=private-messages-{account_id}.csv; filename*=UTF-8''{quote(filename)}-private-messages.csv",
        "Cache-Control": "no-store",
    }
    return StreamingResponse(iter([output.getvalue().encode("utf-8-sig")]), media_type="text/csv", headers=headers)


def private_contact_rows(db, account_id: int, account_name: str, self_id: str) -> tuple[list, int]:
    """确认的客户按 ID 去重；未确认的私聊每个会话保留一行。"""
    history = private_history_map(db, account_id)
    contacts: list[tuple[str, str]] = []
    confirmed: dict[str, tuple[int, tuple[int, int]]] = {}
    unresolved = 0
    for conversation in db.query_all(
            "SELECT conversation_id, wecom_conversation_id, display_name, last_message_at, updated_at "
            "FROM conversations WHERE account_id = ? AND (conversation_type = 'private' OR "
            "(conversation_type = 'customer_service' AND substr(wecom_conversation_id, 1, 2) = 'S:')) "
            "ORDER BY last_message_at DESC, conversation_id", (str(account_id),)):
        messages = history.get(conversation["conversation_id"], [])
        peer_id, nickname, name_rank = private_conversation_profile(conversation, messages, account_name, self_id)
        if not peer_id:
            unresolved += 1
            contacts.append((nickname, ""))
        elif peer_id not in confirmed:
            confirmed[peer_id] = (len(contacts), name_rank)
            contacts.append((nickname, peer_id))
        else:
            index, previous_rank = confirmed[peer_id]
            if nickname and (not contacts[index][0] or name_rank > previous_rank):
                contacts[index] = (nickname, peer_id)
                confirmed[peer_id] = (index, name_rank)
    return contacts, unresolved


@router.get("/accounts/{account_id}/private-contacts/export")
def export_private_contacts(account_id: int, workspaceSlug: str, request: Request):
    """导出当前账号的私聊和群聊 ID；无法确认的 ID 留空。"""
    db = get_db(request)
    with db.connection() as connection:
        require_workspace_account(connection, workspaceSlug, account_id)
        account = connection.execute(
            "SELECT username, corp_name, user_id FROM accounts WHERE id = ?", (account_id,)).fetchone()
    account_name = account["username"] or account["corp_name"] or f"账号 {account_id}"
    contacts, unresolved = private_contact_rows(db, account_id, account_name, account["user_id"] or "")
    groups = db.query_all(
        "SELECT wecom_conversation_id, display_name FROM conversations "
        "WHERE account_id = ? AND (conversation_type = 'group' OR "
        "(COALESCE(conversation_type, '') = '' AND substr(wecom_conversation_id, 1, 2) = 'R:')) "
        "ORDER BY last_message_at DESC, conversation_id",
        (str(account_id),))
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("会话 ID")
    sheet.freeze_panes = "A2"
    sheet.column_dimensions["A"].width = 28
    sheet.column_dimensions["B"].width = 24
    sheet.column_dimensions["C"].width = 12
    sheet.append(["昵称", "企微 ID", "类型"])
    entries = [(nickname, peer_id, "私聊") for nickname, peer_id in contacts]
    for group in groups:
        real_id = (group["wecom_conversation_id"] or "").strip()
        group_id = real_id if real_id.startswith("R:") and len(real_id) > 2 else ""
        entries.append(((group["display_name"] or "").strip() or group_id, group_id, "群聊"))
        if not group_id:
            unresolved += 1
    for nickname, peer_id, kind in entries:
        name_cell = WriteOnlyCell(sheet, value=nickname)
        name_cell.data_type = "s"  # 以 = 开头的昵称或群名同样保存为字符串，不作为公式。
        id_cell = WriteOnlyCell(sheet, value=peer_id)
        id_cell.data_type = "s"
        id_cell.number_format = "@"
        sheet.append([name_cell, id_cell, kind])
    output = io.BytesIO()
    workbook.save(output)
    filename = quote(f"{account_name}-会话ID.xlsx", safe="")
    headers = {
        "Content-Disposition": f"attachment; filename=conversation-ids-{account_id}.xlsx; filename*=UTF-8''{filename}",
        "Cache-Control": "no-store",
        "X-Unresolved-Count": str(unresolved),
    }
    return StreamingResponse(iter([output.getvalue()]),
                             media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers=headers)


def ai_reply_records_available(db) -> bool:
    """待机版本尚未迁移数据库时，记录列表和导出保持可读。"""
    return db.query_one(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ai_reply_records'") is not None


def ai_usage_text(text: str, images: list, base_url: str) -> str:
    """图片仍留在原来的文本列中，以公开媒体地址表示。"""
    text = re.sub(r"(?m)^/media/([^\r\n]+)$",
                  lambda match: f"{base_url}/media/{quote(match.group(1), safe='')}", text or "")
    parts = [text] if text else []
    parts.extend(f"[图片]\n{base_url}/media/{quote(name, safe='')}" for name in images if name)
    return "\n".join(parts)


def ai_usage_context(snapshot: str, base_url: str) -> str:
    """只呈现生成时冻结的 recent_messages，不读取现在的聊天历史。"""
    parts = []
    for message in safe_json_list(snapshot):
        role = "我方" if message.get("direction") == "out" else "客户"
        timestamp = message.get("send_time") or message.get("received_at")
        image_file = message.get("image_file")
        text = message.get("content") or ""
        if message.get("message_type") == "image" and text in ("", "[image]", "[图片]"):
            text = "" if image_file else "[图片]"
        content = ai_usage_text(text, [image_file] if image_file else [], base_url)
        parts.append(f"{role} {format_time(timestamp)}\n{content}")
    return "\n\n".join(parts)


@router.get("/accounts/{account_id}/ai-reply-usage/export")
def export_ai_reply_usage(account_id: int, workspaceSlug: str, request: Request):
    """导出当前账号全部新登记的私聊 AI 建议快照，不伪补历史。"""
    db = get_db(request)
    with db.connection() as connection:
        require_workspace_account(connection, workspaceSlug, account_id)
        account = connection.execute(
            "SELECT username, corp_name FROM accounts WHERE id = ?", (account_id,)).fetchone()
    account_name = account["username"] or account["corp_name"] or f"账号 {account_id}"
    records = db.query_all(
        "SELECT created_at, nickname, customer_id, question, context, original_text, original_images, "
        "actual_text, actual_images, status FROM ai_reply_records "
        "WHERE account_id = ? ORDER BY created_at, row_id",
        (str(account_id),)) if ai_reply_records_available(db) else []
    base_url = ""
    if records:
        from .main import local_base_url
        base_url = local_base_url().rstrip("/")
    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet("私聊AI建议记录")
    sheet.freeze_panes = "A2"
    for column, width in zip("ABCDEFGHI", (13, 10, 22, 26, 48, 64, 56, 56, 14)):
        sheet.column_dimensions[column].width = width
    sheet.append(["日期", "时间", "昵称", "企微（微灵）ID", "客户问题", "上下文", "推荐原文", "实际回复", "状态"])
    statuses = {"direct": "直接采用", "modified": "修改", "unused": "未采用", "not_generated": "未生成"}
    alignment = Alignment(vertical="top", wrap_text=True)
    for record in records:
        created = datetime.fromtimestamp(record["created_at"], BEIJING)
        date_cell = WriteOnlyCell(sheet, value=created.date())
        date_cell.number_format = "yyyy-mm-dd"
        time_cell = WriteOnlyCell(sheet, value=created.time())
        time_cell.number_format = "hh:mm"
        values = [
            record["nickname"], record["customer_id"],
            ai_usage_text(record["question"], [], base_url),
            ai_usage_context(record["context"], base_url),
            ai_usage_text(record["original_text"], safe_json_list(record["original_images"]), base_url),
            ai_usage_text(record["actual_text"], safe_json_list(record["actual_images"]), base_url),
            statuses.get(record["status"], ""),
        ]
        cells = [date_cell, time_cell]
        for value in values:
            cell = WriteOnlyCell(sheet, value=str(value or ""))
            cell.data_type = "s"  # 聊天原文保持字符串，= 开头也不当作 Excel 公式。
            cell.alignment = alignment
            cells.append(cell)
        cells[3].number_format = "@"
        sheet.append(cells)
    sheet.auto_filter.ref = f"A1:I{len(records) + 1}"
    output = io.BytesIO()
    workbook.save(output)
    filename = quote(f"{account_name}-私聊AI建议记录.xlsx", safe="")
    headers = {
        "Content-Disposition": f"attachment; filename=ai-reply-usage-{account_id}.xlsx; filename*=UTF-8''{filename}",
        "Cache-Control": "no-store",
    }
    return StreamingResponse(iter([output.getvalue()]),
                             media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers=headers)


@router.put("/accounts/{account_id}/group-unread")
def set_group_unread(account_id: int, body: GroupUnreadSetting, request: Request):
    db = get_db(request)
    with db.transaction() as connection:
        require_workspace_account(connection, body.workspaceSlug, account_id)
        connection.execute("UPDATE accounts SET hide_group_unread = ? WHERE id = ?", (int(body.hidden), account_id))
    return {"ok": True, "hideGroupUnread": body.hidden}


@router.get("/workspace/{slug}")
def workspace_info(slug: str, request: Request):
    """客服页入口：工作台名称、它的账号、统一配置。工作台不存在返回 404。"""
    db = get_db(request)
    workspace = db.query_one("SELECT id, name, slug FROM workspaces WHERE slug = ?", (slug,))
    if not workspace:
        raise HTTPException(404, "工作台不存在")
    accounts = db.query_all(
        f"SELECT a.id, a.username, a.corp_name, a.logged_in, {account_settings_column(db)} AS hide_group_unread, "
        f"{account_alias_column(db)} AS avatar_alias FROM accounts a "
        "JOIN workspace_accounts wa ON wa.account_id = a.id WHERE wa.workspace_id = ? ORDER BY a.id",
        (workspace["id"],),
    )
    return {
        "name": workspace["name"],
        "slug": workspace["slug"],
        "accounts": [{
            "id": a["id"], "name": a["username"] or a["corp_name"] or f"账号 {a['id']}",
            "mark": (a["username"] or "账")[:1], "offline": not a["logged_in"],
            "avatarAlias": a["avatar_alias"] or "",
            "hideGroupUnread": bool(a["hide_group_unread"]),
        } for a in accounts],
        "config": load_settings(db, workspace["id"]),
    }


@router.post("/conversations/{conversation_id}/read")
def mark_read(conversation_id: str, request: Request):
    """客服在工作台打开了某个会话，记录下来；之后刷新页面仍然显示为已读。"""
    db = get_db(request)
    db.execute(
        "UPDATE conversations SET last_read_at = ? WHERE conversation_id = ?",
        (now_ts(), conversation_id),
    )
    return {"ok": True}


@router.post("/suggestion/action")
def suggestion_action(body: dict, request: Request):
    """展示、填入和编辑绑定精确的建议记录，不改写推荐原文。"""
    cid = str(body.get("conversationId") or "")
    record_id = str(body.get("recordId") or "")
    action = str(body.get("action") or "")
    if not record_id or action not in {"shown", "fill", "edit"}:
        raise HTTPException(400, "请指定建议记录及有效的建议动作")
    try:
        ai_reply_usage.action(get_db(request), cid, record_id, action)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@router.post("/suggestion/dismiss")
def dismiss_suggestion(body: dict, request: Request):
    """精确收起指定建议；旧客户端未传 ID 时绑定当下显示的记录。"""
    db = get_db(request)
    cid = str(body.get("conversationId") or "")
    record_id = str(body.get("recordId") or "")
    try:
        with db.transaction() as connection:
            conversation = connection.execute(
                "SELECT account_id, suggestion_message_id FROM conversations WHERE conversation_id = ?",
                (cid,)).fetchone()
            if conversation is None:
                raise HTTPException(404, "会话不存在")
            source_message_id = conversation["suggestion_message_id"]
            record = None
            if ai_reply_records_available(db):
                if record_id:
                    record = connection.execute(
                        "SELECT record_id, source_message_id FROM ai_reply_records "
                        "WHERE record_id = ? AND cid = ? AND account_id = ?",
                        (record_id, cid, conversation["account_id"])).fetchone()
                else:
                    record = connection.execute(
                        "SELECT record_id, source_message_id FROM ai_reply_records "
                        "WHERE cid = ? AND source_message_id = ? AND account_id = ?",
                        (cid, source_message_id, conversation["account_id"])).fetchone()
            if record_id and record is None:
                raise ValueError("建议记录不属于此会话")
            if record is not None:
                ai_reply_usage.action(db, cid, record["record_id"], "dismiss")
                source_message_id = record["source_message_id"]
            connection.execute(
                "UPDATE conversations SET suggestion_status = 'dismissed' "
                "WHERE conversation_id = ? AND suggestion_message_id IS ?",
                (cid, source_message_id))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@router.get("/workspace/{slug}/conversations")
def workspace_conversations(slug: str, request: Request):
    """客服页的会话列表：该工作台下所有账号的会话，每个会话带未读数、待回复状态和 AI 建议。

    这里不返回消息。会话可能有上千个，把所有消息一起返回会很慢；
    消息在客服打开某个会话时单独读取（见 conversation_messages）。
    """
    db = get_db(request)
    workspace = db.query_one("SELECT id FROM workspaces WHERE slug = ?", (slug,))
    if not workspace:
        raise HTTPException(404, "工作台不存在")
    items = []
    has_ai_records = ai_reply_records_available(db)
    # 客户 ID 来自该账号私聊的入站发送者，群 ID 仍使用真实会话标识。
    for account in db.query_all(
        f"SELECT a.id, a.username, a.corp_name, a.logged_in, a.user_id, {account_settings_column(db)} AS hide_group_unread FROM accounts a "
        "JOIN workspace_accounts wa ON wa.account_id = a.id WHERE wa.workspace_id = ? ORDER BY a.id",
        (workspace["id"],),
    ):
        account_name = account["username"] or account["corp_name"] or f"账号 {account['id']}"
        # 系统提示不改变普通聊天最后一次收发对应的待回复状态。
        # 待回复和未读数：一次性统计出这个账号下所有会话的「最后一条消息是谁发的」和
        # 「客户发来且还没看过的消息数」，避免对每个会话各查一遍（会话可能有上千个）
        pending_ids: set[str] = set()
        for row in db.query_all(
                "SELECT conversation_id, direction FROM messages WHERE id IN "
                "(SELECT MAX(id) FROM messages WHERE account_id = ? AND direction IN ('in', 'out') "
                "GROUP BY conversation_id)", (str(account["id"]),)):
            if row["direction"] == "in":
                pending_ids.add(row["conversation_id"])
        # 内部账号之间的消息照常保存和处理，只是不计入未读。
        unread_rows = db.query_all(
            "SELECT m.conversation_id, COUNT(*) AS n FROM messages m JOIN conversations c ON c.conversation_id = m.conversation_id "
            "WHERE m.account_id = ? AND m.direction = 'in' AND m.received_at > COALESCE(c.last_read_at, 0) "
            "AND NOT EXISTS (SELECT 1 FROM accounts sender WHERE COALESCE(sender.user_id, '') != '' "
            "AND sender.user_id = m.sender_id) GROUP BY m.conversation_id",
            (str(account["id"]),))
        unread_counts = {row["conversation_id"]: row["n"] for row in unread_rows}
        self_id = account["user_id"] or ""
        private_history = private_history_map(db, account["id"])
        # 每个账号一次读出建议绑定，避免列表中的每个会话单独查记录。
        suggestion_records = {
            (row["cid"], row["source_message_id"]): row["record_id"]
            for row in db.query_all(
                "SELECT cid, source_message_id, record_id FROM ai_reply_records WHERE account_id = ?",
                (str(account["id"]),))
        } if has_ai_records else {}
        for conversation in db.query_all(
            "SELECT conversation_id, wecom_conversation_id, display_name, conversation_type, last_message, last_message_at, "
            "last_read_at, suggestion_status, suggestion, suggestion_action, suggestion_images, suggestion_message_id, "
            "message_version FROM conversations WHERE account_id = ? ORDER BY last_message_at DESC",
            (str(account["id"]),),
        ):
            conversation_id = conversation["conversation_id"]
            conversation_type = canonical_conversation_type(
                conversation["conversation_type"], conversation["wecom_conversation_id"])
            # 群聊显示群 ID，私聊只显示入站消息中唯一确定的发送者 ID。
            wecom_id = conversation["wecom_conversation_id"]
            peer_id = wecom_id if conversation_type == "group" else ""
            nickname = ""
            if conversation_type == "private":
                peer_id, nickname, _ = private_conversation_profile(
                    conversation, private_history.get(conversation_id, []), account_name, self_id)
            peer_ids_for_display = [peer_id] if conversation_type == "private" and peer_id else []
            # 未读：最后一条是对方发来的，并且客服还没有在工作台里看过它。
            # 最后一条是客服发的（不管是在工作台里发的，还是直接在企微里发的），不显示未读。
            # 企微的已读上报只表示“对方看了我们的消息”，不能说明客服有没有看过，所以已读只由工作台记录。
            # 按消息到达本服务器的时间比较，和已读时间用的是同一个时钟
            pending = conversation_id in pending_ids
            unread = unread_counts.get(conversation_id, 0) if pending else 0
            raw_unread = unread
            if conversation_type == "group" and account["hide_group_unread"]:
                unread = 0
            display_name = conversation["display_name"] or wecom_id
            if conversation_type == "private":
                display_name = nickname or peer_id or "未知客户"
            try:
                suggestion_images = json.loads(conversation["suggestion_images"] or "[]")
            except ValueError:
                suggestion_images = []
            items.append({
                # id 是本系统内部的会话标识，工作台接口都用它指定会话
                "id": conversation_id,
                # 企微里的真实会话 ID
                "wecomConversationId": wecom_id,
                "peerId": peer_id,
                "peerIds": peer_ids_for_display,
                "accountId": account["id"],
                "accountName": account_name,
                # 没有名称时显示企微的真实会话 ID，不把内部的会话标识显示给客服
                "name": display_name,
                "mark": display_name[:1] or "客",
                "preview": conversation["last_message"] or "",
                "time": format_time(conversation["last_message_at"]),
                # 最后一条消息的时间（秒）
                "lastMessageAt": conversation["last_message_at"] or 0,
                # 消息的版本号：每来一条新消息或下载完成一张图片都加一。工作台据此判断要不要重新读取消息
                "messageVersion": conversation["message_version"] or 0,
                "unread": unread,
                "rawUnread": raw_unread,
                "pending": pending,
                "conversationType": conversation_type,
                "offline": not account["logged_in"],
                "suggestion": {
                    "status": conversation["suggestion_status"] or "",
                    "text": conversation["suggestion"] or "",
                    # reply 可以直接用；clarify 是向客户追问；transfer / reject 需要人工处理
                    "action": conversation["suggestion_action"] or "",
                    "messageId": conversation["suggestion_message_id"] or "",
                    "recordId": suggestion_records.get(
                        (conversation_id, conversation["suggestion_message_id"]), ""),
                    "images": [f"/media/{name}" for name in suggestion_images],
                },
            })
    return {"conversations": items}


@router.get("/conversations/{conversation_id}/messages")
def conversation_messages(conversation_id: str, request: Request):
    """一个会话的全部消息。客服在工作台里打开这个会话时读取。"""
    db = get_db(request)
    messages = db.query_all(
        "SELECT id, direction, message_type, content, sender_name, send_time, received_at, "
        "image_file, audio_file, video_file, mentions "
        "FROM messages WHERE conversation_id = ? ORDER BY id", (conversation_id,))
    # 群成员的 ID 到名称，用于显示消息里 @ 了谁
    member_ids: set[str] = set()
    for message in messages:
        member_ids.update(safe_json_list(message["mentions"]))
    member_names: dict[str, str] = {}
    if member_ids:
        names = db.query_all(
            "SELECT user_id, name FROM group_members WHERE conversation_id = ? AND user_id IN (%s)"
            % ",".join("?" * len(member_ids)), (conversation_id, *member_ids))
        member_names = {row["user_id"]: row["name"] for row in names}
    return {"messages": [{
        "id": str(message["id"]),
        "from": message["direction"],
        # 这条消息是谁发的。群聊里每条消息的发送者不同，显示时要用它
        "senderName": message["sender_name"] or "",
        "time": format_time(message["send_time"]),
        # 带 @ 的消息微灵标为 rich_text（富文本），它的正文同样是文字
        "text": message["content"] if message["direction"] == "system" or message["message_type"] in ("text", "rich_text") else "",
        "images": [f"/media/{message['image_file']}"] if message["image_file"] else [],
        "audioUrl": f"/media/{message['audio_file']}" if message["audio_file"] else "",
        "videoUrl": f"/media/{message['video_file']}" if message["video_file"] else "",
        "kind": message["message_type"] or "text",
        # 消息的原始内容。非文字消息（表情、链接、视频等）在工作台里显示它，例如「[视频]」
        "rawText": message["content"] or "",
        "mentions": [{"userId": user_id, "name": member_names.get(user_id) or user_id}
                     for user_id in safe_json_list(message["mentions"])],
    } for message in messages]}
