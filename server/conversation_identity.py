"""会话的内部标识和企微真实标识。

conversations 表里有两个会话 ID：

- conversation_id：本系统内部的标识，新建的会话用 conv_<uuid>。消息、批次、发送记录等
  表都用它关联会话，工作台接口也用它指定会话。
- wecom_conversation_id：企微里的真实会话 ID（R: 群、S: 私聊）。发给微灵时用它。

同一个真实会话可以出现在多个账号下（两个客服在同一个群里），所以真实 ID 按
「账号 + 真实会话 ID」区分，每个账号各有一行会话。
"""
from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Iterable

from .db import now_ts


def private_peer_ids(conversation_id: str, self_id: str) -> set[str]:
    """取出私聊 ID 中明确与该账号配对的对端，包括旧会话携带的多个 ID。"""
    conversation_id = str(conversation_id or "").strip()
    self_id = str(self_id or "").strip()
    if not conversation_id.startswith("S:") or not self_id:
        return set()
    peers = set()
    for segment in re.split(r"[;,]", conversation_id):
        segment = segment.strip()
        if not segment.startswith("S:"):
            continue
        participants = [value.strip() for value in segment[2:].split("_")]
        if len(participants) != 2 or not participants.count(self_id):
            continue
        peer_id = participants[1] if participants[0] == self_id else participants[0]
        if re.fullmatch(r"[A-Za-z0-9-]+", peer_id):
            peers.add(peer_id)
    return peers


def peer_of(conversation_id: str, self_id: str) -> str | None:
    """只有唯一对端时，才将它用于需要指定单个用户的操作。"""
    peers = private_peer_ids(conversation_id, self_id)
    return next(iter(peers)) if len(peers) == 1 else None


def resolve_private_peer_id(conversation_id: str, self_id: str,
                            sender_ids: Iterable[str] = ()) -> str:
    """展示和导出的客户 ID 只取同账号、同私聊的入站 sender_id，不从会话标识推断。

    忽略空值和本方 ID；有多个不同对方时留空。只有入站记录确实来自本人时才显示自聊 ID。
    """
    self_id = str(self_id or "").strip()
    senders = {str(sender or "").strip() for sender in sender_ids}
    senders = {sender for sender in senders if re.fullmatch(r"[A-Za-z0-9_-]+", sender)}
    peers = senders - {self_id}
    if len(peers) == 1:
        return next(iter(peers))
    if not peers and self_id and senders == {self_id}:
        return self_id
    return ""


_PEER_NAME_PLACEHOLDERS = {
    "", "-", "--", "null", "none", "undefined", "unknown", "unknown user", "n/a", "na",
    "private", "private chat", "user", "customer", "contact", "friend", "unnamed",
    "未知", "未知用户", "未知联系人", "未命名", "未命名会话", "未设置", "无", "暂无", "无昵称",
    "私聊", "私聊会话", "用户", "客户", "联系人", "好友", "对方",
}


def valid_peer_name(name: str, peer_id: str, self_id: str = "", self_name: str = "",
                    conversation_id: str = "") -> str:
    """返回可用的对端人名，ID、占位文字和账号自己的名称返回空字符串。"""
    text = str(name or "").strip()
    base_name = text.partition("@")[0].strip()
    placeholder = base_name.casefold().strip("[]()（）【】 ")
    if placeholder in _PEER_NAME_PLACEHOLDERS:
        return ""
    folded = text.casefold()
    if any(str(value).strip().casefold() in folded for value in (peer_id, self_id, conversation_id)
           if str(value or "").strip()):
        return ""
    if re.search(r"(?:S:|R:|conv_|wxid_|wecom[_:-])", text, re.IGNORECASE):
        return ""
    if self_name and base_name.casefold() == str(self_name).strip().partition("@")[0].strip().casefold():
        return ""
    if re.fullmatch(r"[\d\s-]+|[a-fA-F0-9]{16,}|[a-fA-F0-9-]{36}", base_name):
        return ""
    if re.fullmatch(r"(?:[ow][oum]_|wm|wo|wc|wx)[A-Za-z0-9_-]{8,}", base_name):
        return ""
    if (len(base_name) >= 20 and re.fullmatch(r"[A-Za-z0-9_-]+", base_name)
            and re.search(r"[\d_-]", base_name)):
        return ""
    return text


def private_sender_name(sender_id: str, name: str, peer_ids: set[str], self_id: str,
                        self_name: str, conversation_id: str) -> str:
    """从已知对端发来的消息取昵称，跳过对端的任何 ID 占位。"""
    if sender_id not in peer_ids or str(name or "").strip() in peer_ids:
        return ""
    return valid_peer_name(name, sender_id, self_id, self_name, conversation_id)


def canonical_conversation_type(conversation_type: str | None, wecom_conversation_id: str) -> str:
    """把微灵标记的一对一客服会话归入工作台私聊。"""
    source = str(conversation_type or "").strip()
    if source == "customer_service" and str(wecom_conversation_id or "").startswith("S:"):
        return "private"
    return source or ("group" if str(wecom_conversation_id or "").startswith("R:") else "private")


def new_conversation_id() -> str:
    """生成一个新的内部会话标识。"""
    return f"conv_{uuid.uuid4().hex}"


def ensure_conversation(connection: sqlite3.Connection, account_id: int | str, wecom_conversation_id: str,
                        *, client_id=None, conversation_type=None, display_name='',
                        created_at: int | None = None, updated_at: int | None = None) -> sqlite3.Row:
    """找到或新建「某个账号下的某个真实会话」，返回这一行 conversations 记录。

    返回的 Row 包含 conversation_id（内部标识）、wecom_conversation_id、account_id、conversation_type
    等全部列。调用方用 conversation_id 关联消息和批次，用 wecom_conversation_id 给微灵发消息。

    使用调用者的事务：这里不提交也不回滚。只按账号找建会话，已有的会话原样返回，
    不改动它的名称、已读、AI 建议等任何字段。新建的会话 created_at 和 updated_at 相同。

    两个请求同时第一次遇到同一个「账号 + 真实会话」时，都会查不到然后各自新建，
    其中一个会撞上唯一约束。撞上的那个不报错，改为返回先建好的那一行，
    这样并发到达的消息不会因为建会话而丢失。
    """
    account_ref = str(account_id)
    row = find_conversation(connection, account_ref, wecom_conversation_id)
    if row is not None:
        return row
    now = now_ts()
    try:
        connection.execute(
            "INSERT INTO conversations (conversation_id, wecom_conversation_id, account_id, client_id, conversation_type, "
            "display_name, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (new_conversation_id(), wecom_conversation_id, account_ref, client_id,
             conversation_type or ("group" if wecom_conversation_id.startswith("R:") else "private"),
             display_name or None, created_at if created_at is not None else now,
             updated_at if updated_at is not None else (created_at if created_at is not None else now)),
        )
    except sqlite3.IntegrityError as exc:
        # 只有唯一约束冲突才说明是并发建会话；其他完整性错误（例如账号不存在）照常抛出
        if "UNIQUE" not in str(exc):
            raise
        row = find_conversation(connection, account_ref, wecom_conversation_id)
        if row is None:
            raise
        return row
    return find_conversation(connection, account_ref, wecom_conversation_id)


def find_conversation(connection: sqlite3.Connection, account_id: int | str, wecom_conversation_id: str) -> sqlite3.Row | None:
    """某个账号下的某个真实会话；没有时返回 None。"""
    return connection.execute(
        "SELECT * FROM conversations WHERE account_id = ? AND wecom_conversation_id = ?",
        (str(account_id), wecom_conversation_id),
    ).fetchone()


def wecom_id_of(db, conversation_id: str) -> str | None:
    """一个内部会话标识对应的企微真实会话 ID；找不到会话时返回 None。

    db 是 Database（自己开短连接查询）。在事务里按连接查询的场合用 find_conversation。
    """
    row = db.query_one(
        "SELECT wecom_conversation_id FROM conversations WHERE conversation_id = ?", (conversation_id,))
    return row["wecom_conversation_id"] if row else None


def wecom_id_of_message(message: dict) -> str:
    """一条消息所属的企微真实会话 ID。

    回调处理时放进消息字典里的 wecom_conversation_id 就是它。没有这个键的旧调用
    （例如导入脚本、测试）传进来的 conversation_id 本身就是真实 ID，原样返回。
    """
    return str(message.get("wecom_conversation_id") or message["conversation_id"])


def workspace_link(db, account_id: int, conversation_id: str) -> str:
    """打开工作台并定位到这个账号下这个会话的链接。通知卡片上的按钮用它。

    conversation_id 是内部会话标识，工作台接口用它精确指定会话；链接里再带上账号，
    工作台不必在各个账号之间查找。账号不在任何分组里时返回空字符串。
    """
    import urllib.parse

    from .main import local_base_url
    row = db.query_one(
        "SELECT w.slug FROM workspaces w JOIN workspace_accounts wa ON wa.workspace_id = w.id WHERE wa.account_id = ?",
        (int(account_id),))
    if not row:
        return ""
    return (f"{local_base_url()}/index.html?workspace={urllib.parse.quote(row['slug'])}"
            f"&account={int(account_id)}&conversation={urllib.parse.quote(conversation_id)}")
