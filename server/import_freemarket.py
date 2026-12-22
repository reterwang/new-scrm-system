"""把自由市场系统的历史数据复制进新系统。

数据来源是事先从那台电脑复制到本机的数据库和图片（data/import/freemarket-18082/），
不连接那台电脑，也不改动原来的系统。这个脚本可以重复执行：
已经存在的账号、会话、消息和群成员都会跳过，新系统里已有的数据不会被覆盖。

导入的内容和对应的字段：

| 新系统 | 来自自由市场系统 | 说明 |
|---|---|---|
| accounts | — | 「自由市场运营」账号，登记为未登录 |
| conversations | conversations | 会话 ID、类型、名称、最后一条消息和时间 |
| messages | messages | 消息 ID、会话、发送人、内容、类型、方向、时间、原始报文 |
| messages.image_file | media_files | 客户发来的图片，文件名就是「消息ID.扩展名」 |
| group_members | group_members | 群成员的 ID 和名称 |

不导入：模拟会话、「未知」类型的会话、没有消息 ID 的消息，以及旧系统里
AI 图片识别、客户生命周期、挑货进度等新系统用不到的表。

用法（默认导入到 data/app.db）：
    python -m server.import_freemarket

演练时可以指定数据快照、目标数据库和图片目录：
    python -m server.import_freemarket --source-dir <快照目录> --target-db <副本路径> --media-dir <图片目录>
演练时加上 --link-media，图片用硬链接指向快照里的原图，不复制。正式导入不要用。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

from .conversation_identity import ensure_conversation
from .db import Database
from .runtime_paths import DATA_DIR

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE_DIR = DATA_DIR / "import" / "freemarket-18082"
DEFAULT_TARGET_DB = DATA_DIR / "app.db"
DEFAULT_MEDIA_DIR = DATA_DIR / "media"
# 由命令行参数指定
SOURCE_DIR = DEFAULT_SOURCE_DIR
# 演练时为 True：图片用硬链接，不复制
LINK_MEDIA = False

# 「自由市场运营」账号：它所在电脑的微灵里，这个账号的 Client ID 是 3。
# 微灵的 HTTP 端口是默认的 18160；18082 是那台电脑上旧客服系统 SCRM 的工作台端口，不是微灵的
ACCOUNT_IP = "10.238.120.19"
ACCOUNT_CLIENT_ID = 3
ACCOUNT_HTTP_PORT = 18160
ACCOUNT_USER_ID = "1688857821845826"
ACCOUNT_NAME = "自由市场运营"


def ensure_account(target: sqlite3.Connection) -> int:
    """登记「自由市场运营」账号，返回它的 ID。新系统里已经有这个企微 ID 的账号时直接使用它。

    这个账号目前没有真正连到新系统，所以先登记为未登录。
    """
    now = int(time.time())
    row = target.execute("SELECT id FROM accounts WHERE user_id = ?", (ACCOUNT_USER_ID,)).fetchone()
    if row:
        return int(row["id"])
    target.execute(
        "INSERT INTO nodes (ip, name, created_at, last_seen_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(ip) DO NOTHING", (ACCOUNT_IP, "自由市场电脑", now, now),
    )
    target.execute(
        "INSERT INTO accounts (node_ip, client_id, user_id, username, http_port, logged_in, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 0, ?, ?) "
        "ON CONFLICT(node_ip, client_id) DO UPDATE SET user_id = excluded.user_id, username = excluded.username, "
        "http_port = excluded.http_port, updated_at = excluded.updated_at",
        (ACCOUNT_IP, ACCOUNT_CLIENT_ID, ACCOUNT_USER_ID, ACCOUNT_NAME, ACCOUNT_HTTP_PORT, now, now),
    )
    return int(target.execute("SELECT id FROM accounts WHERE node_ip = ? AND client_id = ?",
                              (ACCOUNT_IP, ACCOUNT_CLIENT_ID)).fetchone()["id"])


def source_image_files(source: sqlite3.Connection) -> dict[str, str]:
    """客户发来的图片：{消息 ID: 本机的图片文件}。

    只取 media/images 下的图片，它们按「消息ID.扩展名」命名。
    挑货记录发出的商品图在 uploads 下，不属于聊天记录。
    """
    files: dict[str, str] = {}
    for row in source.execute(
            "SELECT message_id, file_path FROM media_files WHERE media_type = 'image' AND download_status = 'completed'"):
        parts = Path(row["file_path"].replace("\\", "/")).parts
        if "images" not in parts:
            continue
        local = SOURCE_DIR / "media" / Path(*parts[parts.index("images"):])
        if local.is_file():
            files[str(row["message_id"])] = str(local)
    return files


def imported_message_type(old_type: str, content: str) -> str:
    """把旧系统的消息类型换成新系统的。

    旧系统把文字以外的消息大多标成 non_text，具体是什么写在 content 里：
    有的其实是一段文字，有的存成了「[链接]」「[表情包]」这样的占位文字。
    新系统按类型决定怎么显示：text 和 rich_text 显示正文，其他类型显示「[类型]」。
    所以这里让真正的文字按文字显示，其余的按「其他」显示，正文里保留原来的占位文字。
    """
    text = (content or "").strip()
    if old_type in ("text", "rich_text", "image"):
        return old_type
    if text and not (text.startswith("[") and text.endswith("]")):
        return "text"
    return "other"


def imported_display_name(conversation: sqlite3.Row) -> str:
    """迁移会话的显示名。

    群聊用群名，旧系统存的群名是对的。私聊不能用旧系统存的名字：那里存的是账号自己的名称，
    所有客户都成了同一个名字。所以私聊先留空，等这个会话的消息导入后，
    再从对方发来的消息里取名称（见 peer_display_name）。
    """
    if conversation["conversation_type"] == "group":
        return (conversation["display_name"] or "").strip() or conversation["conversation_id"]
    return ""


def peer_display_name(target: sqlite3.Connection, conversation_id: str, wecom_id: str | None = None) -> str:
    """私聊对方的名称：从对方发来的消息里取。对方从没发过消息时，显示对方的 ID。

    wecom_id 是企微的会话 ID，形式是「S:自己的ID_对方的ID」，用它取出对方的 ID；
    conversation_id 是这个账号下这条会话在新系统里的编号，用它查找消息。
    """
    left, _, right = ((wecom_id or conversation_id)[2:] if (wecom_id or conversation_id).startswith("S:") else "").partition("_")
    self_id = ACCOUNT_USER_ID
    if left == self_id and right == self_id:
        return "自由市场运营（对方未知）"
    peer = right if left == self_id else left if right == self_id else ""
    if not peer:
        return ""
    # 对方从没发过消息时没有名称可取，显示对方的 ID
    row = target.execute(
        "SELECT sender_name FROM messages WHERE conversation_id = ? AND direction = 'in' AND sender_id = ? "
        "AND sender_name != '' ORDER BY id DESC LIMIT 1", (conversation_id, peer)).fetchone()
    if not row:
        return peer
    # 对方在别的会话里发过消息时，名称也可能记在那里
    name = (row[0] or "").strip()
    if not name:
        row = target.execute(
            "SELECT sender_name FROM messages WHERE direction = 'in' AND sender_id = ? AND sender_name != '' "
            "ORDER BY id DESC LIMIT 1", (peer,)).fetchone()
        name = (row[0] or "").strip() if row else ""
    return name or peer


def import_data(target: sqlite3.Connection, source: sqlite3.Connection, account_id: int,
                media_dir: Path) -> dict[str, int]:
    """导入会话、消息、群成员和图片，返回各类新增的数量。"""
    counts = {"conversations": 0, "messages": 0, "images": 0, "members": 0, "skipped": 0, "empty": 0}
    account_ref = str(account_id)
    images = source_image_files(source)
    conversations = source.execute(
        "SELECT * FROM conversations WHERE conversation_type IN ('group', 'private') ORDER BY created_at").fetchall()
    for conversation in conversations:
        wecom_id = conversation["conversation_id"]
        conversation_type = conversation["conversation_type"]
        inserted = 0
        # 会话按「账号 + 企微会话 ID」确定。别的账号下已经有同一个企微会话时，
        # 这里得到的是「自由市场运营」自己的一条记录，不会动到别的账号的会话
        existing = target.execute("SELECT 1 FROM conversations WHERE account_id = ? AND wecom_conversation_id = ?",
                                  (account_ref, wecom_id)).fetchone()
        row = ensure_conversation(target, account_ref, wecom_id,
                                  client_id=conversation["client_id"] or ACCOUNT_CLIENT_ID,
                                  conversation_type=conversation_type, display_name=imported_display_name(conversation))
        conversation_id = row["conversation_id"]
        is_new = existing is None
        if not target.execute("SELECT 1 FROM messages WHERE conversation_id = ?", (conversation_id,)).fetchone():
            counts["conversations"] += 1

        for member in source.execute("SELECT * FROM group_members WHERE conversation_id = ?", (wecom_id,)):
            name = (member["room_nickname"] or member["name"] or "").strip()
            if name:
                counts["members"] += target.execute(
                    "INSERT OR IGNORE INTO group_members (conversation_id, user_id, name, updated_at) VALUES (?, ?, ?, ?)",
                    (conversation_id, member["user_id"], name, member["updated_at"] or int(time.time())),
                ).rowcount

        for message in source.execute("SELECT * FROM messages WHERE conversation_id = ? ORDER BY id", (wecom_id,)):
            message_id = (message["message_id"] or "").strip()
            # 「已读上报」是企微的系统通知，不是聊天消息，不导入
            if not message_id or (message["content"] or "").strip() == "[已读上报]":
                counts["skipped"] += 1
                continue
            # 按账号去重：同一个账号已经存过这条消息时跳过；别的账号收到同一条消息不受影响
            if target.execute("SELECT 1 FROM messages WHERE account_id = ? AND message_id = ?",
                              (account_ref, message_id)).fetchone():
                continue
            content = message["content"] or ""
            message_type = imported_message_type(message["message_type"], content)
            image_file = None
            local = images.get(message_id)
            if local:
                # 新系统的图片按「账号ID-消息ID.扩展名」放在 data/media 里。
                # 不同的账号可能收到同一条消息，文件名带上账号 ID 才不会互相覆盖
                image_file = f"{account_id}-{message_id}{Path(local).suffix.lower()}"
                destination = media_dir / image_file
                if not destination.exists():
                    media_dir.mkdir(parents=True, exist_ok=True)
                    linked = False
                    if LINK_MEDIA:
                        # 演练时用硬链接指向快照里的原图，不再复制一份（只在同一块磁盘上有效）
                        try:
                            os.link(local, destination)
                            linked = True
                        except OSError:
                            pass
                    if not linked:
                        shutil.copy2(local, destination)
                counts["images"] += 1
            target.execute(
                "INSERT INTO messages (message_id, conversation_id, account_id, client_id, conversation_type, sender_id, "
                "sender_name, receiver_id, content, content_type, message_type, event_type, direction, send_time, "
                "received_at, raw_json, image_file, mentions, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (message_id, conversation_id, account_ref,
                 message["client_id"] or conversation["client_id"] or ACCOUNT_CLIENT_ID,
                 conversation["conversation_type"], message["sender_id"], message["sender_name"], message["receiver_id"],
                 content, message["content_type"], message_type, message["event_type"],
                 message["direction"], message["send_time"], message["received_at"] or message["created_at"],
                 message["raw_json"], image_file, message["created_at"] or message["received_at"]),
            )
            counts["messages"] += 1
            inserted += 1
        # 这个会话导入后一条消息都没有：不留在会话列表里。
        # 以后它真的来了消息，系统会自动重新建出这个会话
        if not target.execute("SELECT 1 FROM messages WHERE conversation_id = ?", (conversation_id,)).fetchone():
            target.execute("DELETE FROM conversations WHERE conversation_id = ?", (conversation_id,))
            counts["empty"] += 1
            continue
        # 按新系统的规则补全这个会话。已存在的会话不改名称和已读状态（包括现场的未读），重复导入不覆盖
        # 名称：私聊用对方的名称（从对方发来的消息里取）。已有名称的会话不改
        if is_new and conversation_type == "private":
            target.execute("UPDATE conversations SET display_name = ? WHERE conversation_id = ?",
                           (peer_display_name(target, conversation_id, wecom_id), conversation_id))
        # 有新增的历史消息时版本号加一，工作台据此重新读取这个会话的消息
        if inserted:
            target.execute(
                "UPDATE conversations SET message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ?",
                (conversation_id,))
            # 最后一条消息：取这个会话里真实存在的最后一条，显示方式和工作台一致。
            # 新增的历史消息比会话现在的最后一条更早时（导入后这个会话已经来了新消息）不改摘要
            last = target.execute("SELECT content, message_type, received_at FROM messages WHERE conversation_id = ? "
                                  "ORDER BY id DESC LIMIT 1", (conversation_id,)).fetchone()
            target.execute(
                "UPDATE conversations SET last_message = ?, last_message_at = ?, updated_at = ? "
                "WHERE conversation_id = ? AND COALESCE(last_message_at, 0) <= ?",
                ((last[0] or "")[:200] or f"[{last[1] or '消息'}]", last[2], int(time.time()), conversation_id, last[2]))
        # 迁移进来的都是以前处理过的历史消息，全部算已读：把「上次查看时间」设成这个会话所有消息里最晚的到达时间，
        # 之后新来的消息照常算未读。只对这次新建的会话设置；已存在的会话保留原来的查看状态，包括现场的未读
        if is_new:
            target.execute(
                "UPDATE conversations SET last_read_at = (SELECT MAX(received_at) FROM messages WHERE conversation_id = ?) "
                "WHERE conversation_id = ?", (conversation_id, conversation_id))
    return counts


def main() -> int:
    global SOURCE_DIR, LINK_MEDIA
    parser = argparse.ArgumentParser(description="把自由市场系统的历史数据导入新系统")
    parser.add_argument("--source-dir", type=Path, default=DEFAULT_SOURCE_DIR,
                        help="数据快照目录，里面有 customer_service.db 和 media（默认 data/import/freemarket-18082）")
    parser.add_argument("--target-db", type=Path, default=DEFAULT_TARGET_DB, help="要导入的数据库（默认 data/app.db）")
    parser.add_argument("--media-dir", type=Path, default=DEFAULT_MEDIA_DIR, help="图片存放目录（默认 data/media）")
    parser.add_argument("--link-media", action="store_true",
                        help="演练用：图片用硬链接指向快照里的原图，不复制。正式导入不要用")
    args = parser.parse_args()
    SOURCE_DIR, LINK_MEDIA = args.source_dir, args.link_media
    source_path = SOURCE_DIR / "customer_service.db"
    if not source_path.is_file():
        print("找不到复制过来的数据库：", source_path)
        return 1
    # 先把目标数据库的结构升级成按账号区分的版本（已经升级过的不做任何事）
    if not args.target_db.is_file():
        args.target_db.parent.mkdir(parents=True, exist_ok=True)
    Database(args.target_db).initialize(BASE_DIR / "server" / "schema.sql")
    source = sqlite3.connect(f"file:{source_path.as_posix()}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    target = sqlite3.connect(args.target_db, timeout=30)
    target.row_factory = sqlite3.Row
    target.execute("PRAGMA foreign_keys = ON")
    target.execute("PRAGMA busy_timeout = 30000")
    try:
        target.execute("BEGIN IMMEDIATE")
        account_id = ensure_account(target)
        counts = import_data(target, source, account_id, args.media_dir)
        target.commit()
    except Exception:
        target.rollback()
        raise
    finally:
        target.close()
        source.close()
    print("数据快照:", SOURCE_DIR)
    print("目标数据库:", args.target_db, "，图片目录:", args.media_dir, "（硬链接）" if LINK_MEDIA else "（复制）")
    print("「自由市场运营」账号的 ID:", account_id)
    print("新增会话:", counts["conversations"])
    print("新增消息:", counts["messages"], "，其中带图片的:", counts["images"])
    print("新增群成员:", counts["members"])
    print("跳过没有消息 ID 的消息:", counts["skipped"])
    print("没有消息、未导入的空会话:", counts["empty"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
