"""管理接口：工作台、账号、配置，以及客服回复的发送。"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from . import wecom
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
    for row in db.query_all("SELECT id FROM workspaces"):
        workspace = int(row["id"])
        members = [int(item["account_id"]) for item in db.query_all(
            "SELECT account_id FROM workspace_accounts WHERE workspace_id = ?", (workspace,))]
        drop_notify_owners(db, workspace, members)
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
    rows = db.query_all(
        "SELECT a.id, a.node_ip, a.client_id, a.user_id, a.username, a.corp_name, a.logged_in, a.created_at, "
        "w.id AS workspace_id, w.name AS workspace_name, w.slug AS workspace_slug "
        "FROM accounts a LEFT JOIN workspace_accounts wa ON wa.account_id = a.id "
        "LEFT JOIN workspaces w ON w.id = wa.workspace_id ORDER BY a.id"
    )
    return {"items": [{
        "id": row["id"], "nodeIp": row["node_ip"], "clientId": row["client_id"],
        "userId": row["user_id"], "username": row["username"], "corpName": row["corp_name"],
        "loggedIn": bool(row["logged_in"]), "createdAt": row["created_at"],
        "workspaceId": row["workspace_id"], "workspaceName": row["workspace_name"],
        "workspaceSlug": row["workspace_slug"],
    } for row in rows]}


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


@router.get("/conversations/{conversation_id}/members")
def conversation_members(conversation_id: str, request: Request):
    """群聊的成员列表，用于 @ 时选择成员。"""
    db = get_db(request)
    account = conversation_account(db, conversation_id)
    try:
        items = wecom.group_members(account["node_ip"], account["client_id"], account["wecom_conversation_id"], account["http_port"])
    except wecom.WelingError as exc:
        raise HTTPException(502, f"获取群成员失败：{exc}") from exc
    # 缓存一份，显示消息里 @ 了谁时不用再查微灵。缓存按内部会话标识存放，每个账号各一份
    now = now_ts()
    db.execute("DELETE FROM group_members WHERE conversation_id = ?", (conversation_id,))
    for member in items:
        db.execute("INSERT OR REPLACE INTO group_members (conversation_id, user_id, name, updated_at) VALUES (?, ?, ?, ?)",
                   (conversation_id, member["userId"], member["name"], now))
    return {"items": items}


@router.post("/send/mention")
def send_text_with_mentions(body: SendTextWithMentions, request: Request):
    """在群里发一条文字并 @ 指定成员。"""
    db = get_db(request)
    account = conversation_account(db, body.conversationId)
    with request.app.state.send_queue.lock_for(body.conversationId):
        # 只 @ 仍然在群里的成员，已经退群的人不会被 @ 到
        try:
            member_ids = {member["userId"] for member in wecom.group_members(
                account["node_ip"], account["client_id"], account["wecom_conversation_id"], account["http_port"])}
            at_list = [user_id for user_id in dict.fromkeys(body.atUserIds) if user_id in member_ids]
            if not at_list:
                raise HTTPException(400, "要 @ 的成员不在群里")
            wecom.send_text_with_mentions(account["node_ip"], account["client_id"], account["wecom_conversation_id"],
                                          body.content, at_list)
        except wecom.WelingError as exc:
            raise HTTPException(502, f"发送失败：{exc}") from exc
        # 工作台里显示成实际发出的样子：正文前面带上 @ 的成员。
        # 成员名称来自群成员缓存；@ 消息发出前刚查询过群成员，缓存里还没有时按成员 ID 查询
        names = {row["user_id"]: row["name"] for row in db.query_all(
            "SELECT user_id, name FROM group_members WHERE conversation_id = ?", (body.conversationId,))}
        for user_id in at_list:
            if not names.get(user_id):
                member = wecom.lookup_user(account["node_ip"], int(account["client_id"]), user_id)
                if member and member["name"]:
                    names[user_id] = member["name"]
        # 工作台里保存的正文带上 @ 的成员，显示成实际发出的样子。
        # 发出去的原始正文另外记在 raw_json 里：微灵随后会把这条消息回调一次，按原始正文识别它，避免显示两条
        shown = " ".join(f"@{names.get(user_id) or user_id}" for user_id in at_list)
        shown = f"{shown} {body.content.strip()}".strip() if body.content.strip() else (shown or "[@成员]")
        original = body.content.strip()
        # 微灵把带 @ 的消息标为 rich_text，这里保存成同样的类型，微灵回调这条消息时才能认出是同一条
        message_id = record_sent(db, body.conversationId, account, shown, "rich_text",
                                 mentions=json.dumps(at_list, ensure_ascii=False))
        db.execute("UPDATE messages SET raw_json = ? WHERE message_id = ?",
                   (json.dumps({"sent_content": original}, ensure_ascii=False), message_id))
    return {"ok": True}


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
