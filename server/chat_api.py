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
from pydantic import BaseModel, StrictBool

from .conversation_identity import (
    canonical_conversation_type, private_peer_ids, private_sender_name, valid_peer_name,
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


def private_name_map(db, account_id: int, account_name: str, user_id: str) -> dict[str, str]:
    names: dict[str, str] = {}
    peer_ids: dict[str, set[str]] = {}
    for row in db.query_all(
            "SELECT m.conversation_id, m.sender_id, m.sender_name, c.wecom_conversation_id, c.display_name "
            "FROM messages m JOIN conversations c ON c.conversation_id = m.conversation_id AND c.account_id = m.account_id "
            "WHERE m.account_id = ? AND (c.conversation_type = 'private' OR "
            "(c.conversation_type = 'customer_service' AND substr(c.wecom_conversation_id, 1, 2) = 'S:')) "
            "AND m.direction = 'in' AND m.sender_name IS NOT NULL AND m.sender_name != '' ORDER BY m.id DESC",
            (str(account_id),)):
        cid = row["conversation_id"]
        if cid in names:
            continue
        ids = peer_ids.setdefault(cid, private_peer_ids(row["wecom_conversation_id"], user_id))
        nickname = private_sender_name(row["sender_id"], row["sender_name"], ids, user_id, account_name,
                                       row["wecom_conversation_id"])
        if nickname:
            names[cid] = nickname
    return names


def private_csv_rows(db, account_id: int):
    account = db.query_one(
        "SELECT id, username, corp_name, user_id FROM accounts WHERE id = ?", (str(account_id),))
    if not account:
        return None, None
    account_name = account["username"] or account["corp_name"] or f"账号 {account_id}"
    names = private_name_map(db, account_id, account_name, account["user_id"] or "")
    rows = db.query_all(
        "SELECT c.conversation_id, c.wecom_conversation_id, c.display_name, c.conversation_type, "
        "m.id AS message_row_id, m.message_id, m.direction, m.sender_id, m.sender_name, "
        "m.content, m.message_type, m.send_time, m.received_at, m.image_file, m.mentions "
        "FROM messages m JOIN conversations c ON c.conversation_id = m.conversation_id "
        "AND c.account_id = m.account_id WHERE m.account_id = ? "
        "AND (c.conversation_type = 'private' OR "
        "(c.conversation_type = 'customer_service' AND substr(c.wecom_conversation_id, 1, 2) = 'S:')) "
        "ORDER BY c.last_message_at, m.id", (str(account_id),))
    return account_name, account["user_id"] or "", names, rows


@router.get("/accounts/{account_id}/private-messages/export")
def export_private_messages(account_id: int, workspaceSlug: str, request: Request):
    """导出当前账号全部私聊消息，不受工作台筛选、搜索和分页影响。"""
    db = get_db(request)
    with db.connection() as connection:
        require_workspace_account(connection, workspaceSlug, account_id)
    account_name, self_id, names, rows = private_csv_rows(db, account_id)
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(["账号", "内部会话ID", "企微会话ID", "会话名称", "会话类型", "消息行号",
                     "消息ID", "消息时间", "接收时间", "方向", "发送者ID", "发送者名称",
                     "消息类型", "消息内容", "图片地址", "@成员"])
    for row in rows:
        mentions = safe_json_list(row["mentions"])
        wecom_id = row["wecom_conversation_id"]
        peer_ids = private_peer_ids(wecom_id, self_id)
        peer_id = next(iter(peer_ids)) if len(peer_ids) == 1 else ""
        stored = row["display_name"] or wecom_id
        display_name = "" if stored.strip() in peer_ids else valid_peer_name(
            stored, peer_id, self_id, account_name, wecom_id)
        display_name = display_name or names.get(row["conversation_id"]) or peer_id or wecom_id
        image_url = ""
        if row["image_file"]:
            from .main import local_base_url
            image_url = f"{local_base_url()}/media/{quote(row['image_file'])}"
        writer.writerow([csv_cell(account_name), csv_cell(row["conversation_id"]),
                         csv_cell(row["wecom_conversation_id"]), csv_cell(display_name),
                         "私聊", row["message_row_id"], csv_cell(row["message_id"]),
                         csv_cell(format_time(row["send_time"])), csv_cell(format_time(row["received_at"])),
                         "收到" if row["direction"] == "in" else "发出", csv_cell(row["sender_id"]),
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
        f"SELECT a.id, a.username, a.corp_name, a.logged_in, {account_settings_column(db)} AS hide_group_unread FROM accounts a "
        "JOIN workspace_accounts wa ON wa.account_id = a.id WHERE wa.workspace_id = ? ORDER BY a.id",
        (workspace["id"],),
    )
    return {
        "name": workspace["name"],
        "slug": workspace["slug"],
        "accounts": [{
            "id": a["id"], "name": a["username"] or a["corp_name"] or f"账号 {a['id']}",
            "mark": (a["username"] or "账")[:1], "offline": not a["logged_in"],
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


@router.post("/suggestion/dismiss")
def dismiss_suggestion(body: dict, request: Request):
    """客服忽略了这条 AI 建议，之后不再显示。"""
    db = get_db(request)
    db.execute(
        "UPDATE conversations SET suggestion_status = 'dismissed' WHERE conversation_id = ?",
        (str(body.get("conversationId") or ""),),
    )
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
    # user_id 是这个账号自己的企微 ID，用来从私聊的会话 ID 里分辨出对方
    for account in db.query_all(
        f"SELECT a.id, a.username, a.corp_name, a.logged_in, a.user_id, {account_settings_column(db)} AS hide_group_unread FROM accounts a "
        "JOIN workspace_accounts wa ON wa.account_id = a.id WHERE wa.workspace_id = ? ORDER BY a.id",
        (workspace["id"],),
    ):
        account_name = account["username"] or account["corp_name"] or f"账号 {account['id']}"
        # 待回复和未读数：一次性统计出这个账号下所有会话的「最后一条消息是谁发的」和
        # 「客户发来且还没看过的消息数」，避免对每个会话各查一遍（会话可能有上千个）
        pending_ids: set[str] = set()
        for row in db.query_all(
                "SELECT conversation_id, direction FROM messages WHERE id IN "
                "(SELECT MAX(id) FROM messages WHERE account_id = ? GROUP BY conversation_id)", (str(account["id"]),)):
            if row["direction"] == "in":
                pending_ids.add(row["conversation_id"])
        unread_rows = db.query_all(
            "SELECT m.conversation_id, COUNT(*) AS n FROM messages m JOIN conversations c ON c.conversation_id = m.conversation_id "
            "WHERE m.account_id = ? AND m.direction = 'in' AND m.received_at > COALESCE(c.last_read_at, 0) GROUP BY m.conversation_id",
            (str(account["id"]),))
        unread_counts = {row["conversation_id"]: row["n"] for row in unread_rows}
        self_id = account["user_id"] or ""
        private_names = {}
        peer_ids_by_conversation = {}
        for history in db.query_all(
                "SELECT m.conversation_id, m.sender_id, m.sender_name, c.wecom_conversation_id "
                "FROM messages m JOIN conversations c ON c.conversation_id = m.conversation_id "
                "WHERE m.account_id = ? AND c.account_id = ? AND "
                "(c.conversation_type = 'private' OR "
                "(c.conversation_type = 'customer_service' AND substr(c.wecom_conversation_id, 1, 2) = 'S:')) "
                "AND m.direction = 'in' AND m.sender_name IS NOT NULL AND m.sender_name != '' "
                "ORDER BY m.id DESC", (str(account["id"]), str(account["id"]))):
            cid = history["conversation_id"]
            if cid in private_names:
                continue
            wecom_id = history["wecom_conversation_id"]
            if cid not in peer_ids_by_conversation:
                peer_ids_by_conversation[cid] = private_peer_ids(wecom_id, self_id)
            nickname = private_sender_name(history["sender_id"], history["sender_name"],
                                           peer_ids_by_conversation[cid], self_id, account_name, wecom_id)
            if nickname:
                private_names[cid] = nickname
        for conversation in db.query_all(
            "SELECT conversation_id, wecom_conversation_id, display_name, conversation_type, last_message, last_message_at, "
            "last_read_at, suggestion_status, suggestion, suggestion_action, suggestion_images, suggestion_message_id, "
            "message_version FROM conversations WHERE account_id = ? ORDER BY last_message_at DESC",
            (str(account["id"]),),
        ):
            conversation_id = conversation["conversation_id"]
            conversation_type = canonical_conversation_type(
                conversation["conversation_type"], conversation["wecom_conversation_id"])
            # 对方的 ID，显示在客户信息里。群聊是 R: 开头的真实群 ID；私聊从真实会话 ID 里取出对方的用户 ID
            wecom_id = conversation["wecom_conversation_id"]
            peer_ids = set()
            peer_id = wecom_id if conversation_type == "group" else ""
            if conversation_type == "private":
                peer_ids = peer_ids_by_conversation.get(conversation_id)
                if peer_ids is None:
                    peer_ids = private_peer_ids(wecom_id, self_id)
                if len(peer_ids) == 1:
                    peer_id = next(iter(peer_ids))
            peer_ids_for_display = sorted(peer_ids) if conversation_type == "private" else []
            if conversation_type == "private" and not peer_id and len(peer_ids_for_display) == 1:
                peer_id = peer_ids_for_display[0]
            # 双方都是当前客服 ID 的自聊会话也保留这个 ID，供详情和复制使用。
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
                nickname = "" if display_name.strip() in peer_ids else valid_peer_name(
                    display_name, peer_id, self_id, account_name, wecom_id)
                display_name = nickname or private_names.get(conversation_id) or peer_id or wecom_id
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
                    "images": [f"/media/{name}" for name in suggestion_images],
                },
            })
    return {"conversations": items}


@router.get("/conversations/{conversation_id}/messages")
def conversation_messages(conversation_id: str, request: Request):
    """一个会话的全部消息。客服在工作台里打开这个会话时读取。"""
    db = get_db(request)
    messages = db.query_all(
        "SELECT direction, message_type, content, sender_name, send_time, received_at, image_file, mentions "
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
        "from": message["direction"],
        # 这条消息是谁发的。群聊里每条消息的发送者不同，显示时要用它
        "senderName": message["sender_name"] or "",
        "time": format_time(message["send_time"]),
        # 带 @ 的消息微灵标为 rich_text（富文本），它的正文同样是文字
        "text": message["content"] if message["message_type"] in ("text", "rich_text") else "",
        "images": [f"/media/{message['image_file']}"] if message["image_file"] else [],
        "kind": message["message_type"] or "text",
        # 消息的原始内容。非文字消息（表情、链接、视频等）在工作台里显示它，例如「[视频]」
        "rawText": message["content"] or "",
        "mentions": [{"userId": user_id, "name": member_names.get(user_id) or user_id}
                     for user_id in safe_json_list(message["mentions"])],
    } for message in messages]}
