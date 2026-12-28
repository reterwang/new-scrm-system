"""管理接口：工作台、账号、配置，以及客服回复的发送。"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from . import wecom
from .ai_runtime import ai_reply_usage
from .account_status import account_login_status
from .db import Database, now_ts
from .runtime_paths import MEDIA_DIR, active_work

router = APIRouter(prefix="/api")

# 客服上传的待发图片和 AI 回复的图片都放在这里，通过 /media 访问
UPLOAD_DIR = MEDIA_DIR


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=32)
    slug: str = Field(min_length=1, max_length=36, pattern=r"^[a-zA-Z0-9-]+$")


class WorkspaceMembers(BaseModel):
    accountIds: list[int]


class AccountAvatarAlias(BaseModel):
    alias: str = Field(max_length=2)


class SendText(BaseModel):
    conversationId: str = Field(min_length=1)
    content: str = Field(min_length=1, max_length=4000)


class SendImages(BaseModel):
    conversationId: str = Field(min_length=1)
    files: list[str] = Field(min_length=1)


class SuggestionDismiss(BaseModel):
    conversationId: str = Field(min_length=1)


class SendTextWithMentions(BaseModel):
    conversationId: str = Field(min_length=1)
    # 只 @ 人不带文字时，正文可以为空
    content: str = Field(default="", max_length=4000)
    atUserIds: list[str] = Field(min_length=1)


class SendReply(BaseModel):
    conversationId: str = Field(min_length=1)
    content: str = Field(default="", max_length=4000)
    files: list[str] = Field(default_factory=list, max_length=20)
    atUserIds: list[str] = Field(default_factory=list)
    suggestionId: str = ""
    operationId: str = Field(min_length=1, max_length=128)


def get_db(request: Request) -> Database:
    return request.app.state.db


def conversation_account(db: Database, conversation_id: str) -> dict:
    """会话所属的企微账号和它的企微真实会话 ID；找不到会话时返回 404。

    接口用内部会话标识指定会话。返回值里的 wecom_conversation_id 是企微的真实会话 ID，
    发给微灵的请求只用它。
    """
    row = db.query_one(
        "SELECT a.id, a.node_ip, a.client_id, a.user_id, a.username, a.logged_in, a.http_port, "
        "c.wecom_conversation_id, c.conversation_type "
        "FROM conversations c JOIN accounts a ON a.id = CAST(c.account_id AS INTEGER) "
        "WHERE c.conversation_id = ?",
        (conversation_id,),
    )
    if not row:
        raise HTTPException(404, "会话不存在")
    return dict(row)


def record_sent(db: Database, conversation_id: str, account: dict, content: str, message_type: str,
                image_file: str | None = None, mentions: str | None = None) -> str:
    """客服发出的消息也要入库，工作台刷新后它仍然显示在聊天记录里。

    conversation_id 是内部会话标识，消息记在这个账号下的这条会话上（account 见 conversation_account）。
    """
    now = now_ts()
    message_id = f"out-{uuid.uuid4().hex}"
    # 消息和会话的摘要、版本号一起写入：工作台不会读到「版本号变了、消息还没存进去」的中间状态
    with db.connection() as connection:
        connection.execute(
            "INSERT INTO messages (message_id, conversation_id, account_id, client_id, conversation_type, "
            "sender_id, sender_name, receiver_id, content, message_type, event_type, direction, send_time, "
            "received_at, raw_json, image_file, mentions, created_at) "
            "SELECT ?, c.conversation_id, ?, ?, c.conversation_type, ?, ?, '', ?, ?, NULL, 'out', ?, ?, '{}', ?, ?, ? "
            "FROM conversations c WHERE c.conversation_id = ? AND c.account_id = ?",
            (message_id, str(account["id"]), account["client_id"],
             account["user_id"] or "", account["username"] or "", content,
             message_type, now, now, image_file, mentions, now, conversation_id, str(account["id"])),
        )
        connection.execute(
            "UPDATE conversations SET last_message = ?, last_message_at = ?, last_read_at = ?, updated_at = ?, "
            "message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ? AND account_id = ?",
            (content[:200] or "[图片]", now, now, now, conversation_id, str(account["id"])),
        )
    return message_id


@router.get("/workspaces")
def list_workspaces(request: Request):
    db = get_db(request)
    rows = db.query_all(
        "SELECT w.id, w.name, w.slug, GROUP_CONCAT(wa.account_id) AS account_ids "
        "FROM workspaces w LEFT JOIN workspace_accounts wa ON wa.workspace_id = w.id "
        "GROUP BY w.id ORDER BY w.id"
    )
    return {"items": [{
        "id": row["id"], "name": row["name"], "slug": row["slug"],
        "accountIds": [int(x) for x in row["account_ids"].split(",")] if row["account_ids"] else [],
    } for row in rows]}


@router.post("/workspaces", status_code=201)
def create_workspace(body: WorkspaceCreate, request: Request):
    db = get_db(request)
    if db.query_one("SELECT 1 FROM workspaces WHERE slug = ?", (body.slug,)):
        raise HTTPException(409, "该链接标识已被使用")
    workspace_id = db.execute("INSERT INTO workspaces (name, slug, created_at) VALUES (?, ?, ?)",
                              (body.name, body.slug, now_ts()))
    # 新分组带上默认的几条快捷输入
    from .quick_input_api import ensure_default_items
    ensure_default_items(db, int(workspace_id))
    return list_workspaces(request)


@router.delete("/workspaces/{workspace_id}")
def delete_workspace(workspace_id: int, request: Request):
    db = get_db(request)
    db.execute("DELETE FROM workspace_accounts WHERE workspace_id = ?", (workspace_id,))
    db.execute("DELETE FROM workspaces WHERE id = ?", (workspace_id,))
    return {"ok": True}


@router.put("/workspaces/{workspace_id}/accounts")
def set_workspace_accounts(workspace_id: int, body: WorkspaceMembers, request: Request):
    db = get_db(request)
    if not db.query_one("SELECT 1 FROM workspaces WHERE id = ?", (workspace_id,)):
        raise HTTPException(404, "工作台不存在")
    # 一个账号只能属于一个工作台：先从其他工作台移出，再加入目标工作台
    db.execute("DELETE FROM workspace_accounts WHERE account_id IN "
               "(SELECT account_id FROM workspace_accounts WHERE workspace_id != ? AND account_id IN (%s))"
               % ",".join("?" * len(body.accountIds)),
               (workspace_id, *body.accountIds) if body.accountIds else (workspace_id,))
    db.execute("DELETE FROM workspace_accounts WHERE workspace_id = ?", (workspace_id,))
    now = now_ts()
    for account_id in body.accountIds:
        db.execute("INSERT OR REPLACE INTO workspace_accounts (account_id, workspace_id, created_at) VALUES (?, ?, ?)",
                   (account_id, workspace_id, now))
    # 账号离开分组后，分组设置里为它指定的「@ 账号所有者」随之取消；账号重新加入后需要重新指定。
    # 账号可能是从别的分组移过来的，所以每个分组都按它现在实际有的账号清理
    from .settings import prune_ai_usage_report_accounts, prune_new_friend_members
    for row in db.query_all("SELECT id FROM workspaces"):
        workspace = int(row["id"])
        members = [int(item["account_id"]) for item in db.query_all(
            "SELECT account_id FROM workspace_accounts WHERE workspace_id = ?", (workspace,))]
        drop_notify_owners(db, workspace, members)
        prune_new_friend_members(db, workspace)
        prune_ai_usage_report_accounts(db, workspace)
    return {"ok": True}


def drop_notify_owners(db, workspace_id: int, account_ids: list[int]) -> None:
    """分组设置里的「账号对应的人」只保留仍然属于这个分组的账号。没有变化时不写数据库。"""
    row = db.query_one("SELECT settings FROM workspaces WHERE id = ?", (workspace_id,))
    if not row or not row["settings"]:
        return
    settings = json.loads(row["settings"])
    owners = settings.get("notifyOwners") or {}
    kept = {key: value for key, value in owners.items() if int(key) in account_ids}
    if kept == owners:
        return
    settings["notifyOwners"] = kept
    db.execute("UPDATE workspaces SET settings = ? WHERE id = ?",
               (json.dumps(settings, ensure_ascii=False), workspace_id))


@router.get("/accounts")
def list_accounts(request: Request):
    db = get_db(request)
    columns = {row["name"] for row in db.query_all("PRAGMA table_info(accounts)")}
    # 待机后端在正式迁移前也能读取账号列表。
    avatar_alias = "a.avatar_alias" if "avatar_alias" in columns else "NULL"
    last_received = "a.last_message_received_at" if "last_message_received_at" in columns else (
        "(SELECT MAX(received_at) FROM messages WHERE account_id = CAST(a.id AS TEXT) "
        "AND event_type IN (11041,11042,11043,11044,11045))")
    rows = db.query_all(
        "SELECT a.id, a.node_ip, a.client_id, a.user_id, a.username, a.corp_name, a.logged_in, a.created_at, "
        f"{avatar_alias} AS avatar_alias, {last_received} AS last_message_received_at, "
        "w.id AS workspace_id, w.name AS workspace_name, w.slug AS workspace_slug "
        "FROM accounts a LEFT JOIN workspace_accounts wa ON wa.account_id = a.id "
        "LEFT JOIN workspaces w ON w.id = wa.workspace_id ORDER BY a.id"
    )
    now = now_ts()
    return {"items": [{
        "id": row["id"], "nodeIp": row["node_ip"], "clientId": row["client_id"],
        "userId": row["user_id"], "username": row["username"], "corpName": row["corp_name"],
        "avatarAlias": row["avatar_alias"] or "",
        "loggedIn": bool(row["logged_in"]), "createdAt": row["created_at"],
        "loginStatus": account_login_status(row, now),
        "lastMessageReceivedAt": row["last_message_received_at"],
        "workspaceId": row["workspace_id"], "workspaceName": row["workspace_name"],
        "workspaceSlug": row["workspace_slug"],
    } for row in rows]}


@router.put("/accounts/{account_id}/avatar-alias")
def set_account_avatar_alias(account_id: int, body: AccountAvatarAlias, request: Request):
    """别名只用于工作台账号头像，不修改企微名称和发送身份。"""
    db = get_db(request)
    alias = body.alias.strip()
    with db.transaction() as connection:
        cursor = connection.execute("UPDATE accounts SET avatar_alias = ? WHERE id = ?", (alias, account_id))
        if not cursor.rowcount:
            raise HTTPException(404, "账号不存在")
    return {"ok": True, "avatarAlias": alias}


@router.get("/nodes")
def list_nodes(request: Request):
    db = get_db(request)
    return {"items": [dict(row) for row in db.query_all("SELECT * FROM nodes ORDER BY ip")]}


@router.post("/send/text")
def send_text(body: SendText, request: Request):
    """客服回复文字：先交给微灵发出，成功后写入聊天记录。"""
    db = get_db(request)
    account = conversation_account(db, body.conversationId)
    with request.app.state.send_queue.lock_for(body.conversationId):
        try:
            wecom.send_text(account["node_ip"], account["client_id"], account["wecom_conversation_id"], body.content)
        except wecom.WelingError as exc:
            raise HTTPException(502, f"发送失败：{exc}") from exc
        message_id = record_sent(db, body.conversationId, account, body.content, "text")
    return {"ok": True, "messageId": message_id}


@router.post("/send/image")
def send_image(body: SendImages, request: Request):
    """客服发送图片：图片已经通过 /api/upload 传到本机，这里让微灵逐张发出。"""
    db = get_db(request)
    account = conversation_account(db, body.conversationId)
    # 只允许发送 media 目录里已经上传成功的文件，路径里不能带目录
    files = [name for name in body.files if "/" not in name and "\\" not in name and ".." not in name]
    if not files:
        raise HTTPException(400, "没有可发送的图片")
    with request.app.state.send_queue.lock_for(body.conversationId):
        for name in files:
            try:
                wecom.send_image(account["node_ip"], account["client_id"], account["wecom_conversation_id"], UPLOAD_DIR / name)
            except wecom.WelingError as exc:
                raise HTTPException(502, f"图片发送失败：{exc}") from exc
            record_sent(db, body.conversationId, account, "", "image", image_file=name)
    return {"ok": True}


def reply_group_members(db: Database, conversation_id: str, account: dict,
                        required_ids: list[str] | None = None) -> list[dict]:
    """选人和发送共用一分钟的成员缓存，新加入的成员可立即重新查询。"""
    now = now_ts()
    cached = db.query_all(
        "SELECT user_id, name, updated_at FROM group_members WHERE conversation_id = ?",
        (conversation_id,))
    if cached and min(row["updated_at"] for row in cached) >= now - 60:
        cached_ids = {row["user_id"] for row in cached}
        if not required_ids or set(required_ids) <= cached_ids:
            return [{"userId": row["user_id"], "name": row["name"]} for row in cached]
    items = wecom.group_members(account["node_ip"], account["client_id"],
                                account["wecom_conversation_id"], account["http_port"])
    refreshed_at = now_ts()
    # 一次提交整批成员，避免逐成员提交拖慢回调和发送。
    with db.transaction() as connection:
        previous = {row["user_id"]: row["name"] for row in connection.execute(
            "SELECT user_id, name FROM group_members WHERE conversation_id = ?", (conversation_id,))}
        connection.execute("DELETE FROM group_members WHERE conversation_id = ?", (conversation_id,))
        connection.executemany(
            "INSERT OR REPLACE INTO group_members (conversation_id, user_id, name, updated_at) VALUES (?, ?, ?, ?)",
            [(conversation_id, member["userId"], member["name"], refreshed_at) for member in items])
        if previous != {member["userId"]: member["name"] for member in items}:
            connection.execute("UPDATE conversations SET message_version = message_version + 1 "
                               "WHERE conversation_id = ?", (conversation_id,))
    return items


@router.get("/conversations/{conversation_id}/members")
def conversation_members(conversation_id: str, request: Request):
    """群聊的成员列表，用于 @ 时选择成员。"""
    db = get_db(request)
    account = conversation_account(db, conversation_id)
    try:
        items = reply_group_members(db, conversation_id, account)
    except wecom.WelingError as exc:
        raise HTTPException(502, f"获取群成员失败：{exc}") from exc
    return {"items": items}


def send_mentioned_reply(db: Database, conversation_id: str, account: dict,
                         content: str, user_ids: list[str]) -> tuple[str, str]:
    """发送并保存实际带 @ 的正文，由调用方持有会话发送锁。"""
    members = reply_group_members(db, conversation_id, account, user_ids)
    member_ids = {member["userId"] for member in members}
    at_list = [user_id for user_id in dict.fromkeys(user_ids) if user_id in member_ids]
    if not at_list:
        raise HTTPException(400, "要 @ 的成员不在群里")
    # 名称在外发前查好，避免发出后因查询失败而丢掉成功进度。
    names = {member["userId"]: member["name"] for member in members}
    for user_id in at_list:
        if not names.get(user_id):
            member = wecom.lookup_user(account["node_ip"], int(account["client_id"]), user_id)
            if member and member["name"]:
                names[user_id] = member["name"]
    wecom.send_text_with_mentions(account["node_ip"], account["client_id"], account["wecom_conversation_id"],
                                  content, at_list, http_port=account["http_port"])
    shown = " ".join(f"@{names.get(user_id) or user_id}" for user_id in at_list)
    shown = f"{shown} {content.strip()}".strip() if content.strip() else (shown or "[@成员]")
    # 原始正文用于识别随后到达的微灵回显。
    message_id = record_sent(db, conversation_id, account, shown, "rich_text",
                             mentions=json.dumps(at_list, ensure_ascii=False))
    db.execute("UPDATE messages SET raw_json = ? WHERE message_id = ?",
               (json.dumps({"sent_content": content.strip()}, ensure_ascii=False), message_id))
    return message_id, shown


@router.post("/send/mention")
def send_text_with_mentions(body: SendTextWithMentions, request: Request):
    """在群里发一条文字并 @ 指定成员。"""
    db = get_db(request)
    account = conversation_account(db, body.conversationId)
    with request.app.state.send_queue.lock_for(body.conversationId):
        try:
            message_id, _ = send_mentioned_reply(db, body.conversationId, account, body.content, body.atUserIds)
        except wecom.WelingError as exc:
            raise HTTPException(502, f"发送失败：{exc}") from exc
    return {"ok": True, "messageId": message_id}


def reply_result(db: Database, conversation_id: str, message_ids: list[str]) -> dict:
    """发送后只返回当前会话的状态，工作台不用等待整个分组刷新。"""
    from .chat_api import format_time

    row = db.query_one(
        "SELECT c.conversation_id, c.message_version, c.last_message, c.last_message_at, "
        "(SELECT direction FROM messages WHERE conversation_id = c.conversation_id "
        "AND direction IN ('in', 'out') ORDER BY id DESC LIMIT 1) AS last_direction, "
        "(SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.conversation_id "
        "AND m.direction = 'in' AND m.received_at > COALESCE(c.last_read_at, 0) "
        "AND NOT EXISTS (SELECT 1 FROM accounts sender WHERE COALESCE(sender.user_id, '') != '' "
        "AND sender.user_id = m.sender_id)) AS unread "
        "FROM conversations c WHERE c.conversation_id = ?", (conversation_id,))
    result = {"ok": True, "messageIds": message_ids}
    if row:
        pending = row["last_direction"] == "in"
        unread = row["unread"] if pending else 0
        result["conversation"] = {
            "id": conversation_id, "messageVersion": row["message_version"],
            "preview": row["last_message"] or "", "lastMessageAt": row["last_message_at"] or 0,
            "time": format_time(row["last_message_at"]), "pending": pending,
            "unread": unread, "rawUnread": unread,
        }
    return result


@router.post("/send/reply")
def send_reply(body: SendReply, request: Request):
    """一次提交文字、图片和建议来源，每一步成功后保存进度。"""
    db = get_db(request)
    account = conversation_account(db, body.conversationId)
    text = body.content.strip()
    if not text and not body.files and not body.atUserIds:
        raise HTTPException(400, "没有可发送的内容")
    for name in body.files:
        if not name or "/" in name or "\\" in name or ".." in name or not (UPLOAD_DIR / name).is_file():
            raise HTTPException(400, "待发送的图片不存在，请重新选择")
    with request.app.state.send_queue.lock_for(body.conversationId):
        current = db.query_one("SELECT suggestion_message_id FROM conversations WHERE conversation_id = ?",
                               (body.conversationId,))
        current_source = current["suggestion_message_id"] if current else ""
        try:
            operation = ai_reply_usage.begin_send(db, body.conversationId, body.operationId,
                                                  body.suggestionId, text, body.files, body.atUserIds)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if operation["state"] == "sent":
            return reply_result(db, body.conversationId, operation["message_ids"])
        if operation["state"] != "new":
            raise HTTPException(409, "这次发送已有成功内容或结果待确认，请先查看聊天记录，勿重复发送。")
        ai_reply_usage.start_send(db, body.operationId)
        try:
            if body.atUserIds:
                message_id, shown = send_mentioned_reply(db, body.conversationId, account, text, body.atUserIds)
                ai_reply_usage.sent_part(db, body.operationId, message_id, text=shown)
            elif text:
                wecom.send_text(account["node_ip"], account["client_id"], account["wecom_conversation_id"],
                                text, http_port=account["http_port"])
                with db.transaction():
                    message_id = record_sent(db, body.conversationId, account, text, "text")
                    ai_reply_usage.sent_part(db, body.operationId, message_id, text=text)
            for name in body.files:
                wecom.send_image(account["node_ip"], account["client_id"], account["wecom_conversation_id"],
                                 UPLOAD_DIR / name, http_port=account["http_port"])
                with db.transaction():
                    message_id = record_sent(db, body.conversationId, account, "", "image", image_file=name)
                    ai_reply_usage.sent_part(db, body.operationId, message_id, image_file=name)
            with db.transaction():
                ai_reply_usage.finish_send(db, body.operationId)
                # 群聊没有使用记录，仍收起发送开始时的建议，不影响后来到达的新建议。
                if account["conversation_type"] == "group":
                    db.execute("UPDATE conversations SET suggestion_status = 'dismissed' "
                               "WHERE conversation_id = ? AND suggestion_message_id = ?",
                               (body.conversationId, current_source))
        except wecom.WelingError as exc:
            uncertain = not str(exc).startswith(("微灵返回失败：", "当前后端未生效"))
            ai_reply_usage.finish_send(db, body.operationId, error=str(exc), uncertain=uncertain)
            raise HTTPException(502, f"发送失败：{exc}") from exc
        except HTTPException as exc:
            ai_reply_usage.finish_send(db, body.operationId, error=str(exc.detail))
            raise
        except Exception as exc:
            ai_reply_usage.finish_send(db, body.operationId, error=str(exc), uncertain=True)
            raise
    operation = ai_reply_usage.operation(db, body.operationId)
    return reply_result(db, body.conversationId, operation["message_ids"])


@router.post("/upload")
async def upload_image(request: Request):
    """接收客服选择的一张图片，保存到 data/media。请求体就是图片本身的字节。"""
    data = await request.body()
    return await run_in_threadpool(store_upload, data)


def store_upload(data: bytes):
    with active_work() as admitted:
        if not admitted:
            raise HTTPException(503, "当前版本待机")
        try:
            extension, _ = wecom.sniff_image_type(data)
        except wecom.WelingError as exc:
            raise HTTPException(400, str(exc)) from exc
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        name = f"upload-{uuid.uuid4().hex}{extension}"
        (UPLOAD_DIR / name).write_bytes(data)
        return {"file": name, "url": f"/media/{name}"}
