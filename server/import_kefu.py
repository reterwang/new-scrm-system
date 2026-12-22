"""把旧客服系统里「侠客汇小二」账号的历史数据复制进新系统。

数据来源是事先从那台电脑复制到本机的数据库和图片（data/import/kefu-18080/），
不连接那台电脑，也不改动原来的系统。这个脚本可以重复执行：
这个账号已经存在的会话和消息都会跳过，其他账号的数据不会被改动。

导入的内容和对应的字段：

| 新系统 | 来自旧客服系统 | 说明 |
|---|---|---|
| accounts | — | 「侠客汇小二」账号，按企微 ID 查找，登记为未登录、未分组 |
| conversations | conversations | 只导入 R: 开头的群和 S: 开头的私聊；同一个会话在别的账号下已有记录时，为这个账号另建一条 |
| messages | messages | 消息 ID、会话、发送人、内容、类型、方向、时间、原始报文 |
| messages.image_file | media_files | 已下载完成的图片，客户发来的和客服发出的都算 |
| group_members | group_members | 群成员的 ID 和名称 |

不导入：「已读上报」这类系统通知、没有消息 ID 的消息、C: / Y: 开头的系统会话，
以及旧系统里 AI 识别、自动任务、回复记录等新系统用不到的表。
导入的都是历史记录：每个会话全部算已读，不触发任何自动流程。

用法（默认导入到 data/app.db，数据来源是 data/import/kefu-18080/）：
    python -m server.import_kefu

演练时可以指定数据快照、目标数据库和图片目录（数据快照就是从旧客服电脑取回来的那个目录）：
    python -m server.import_kefu --source-dir <快照目录> --target-db <副本路径> --media-dir <图片目录>

演练时加上 --link-media，图片用硬链接指向快照里的原图，不再复制一份（只在同一块磁盘上有效）。
正式导入不要用 --link-media。
导入前会先把目标数据库的结构升级成按账号区分的版本（已经升级过的不做任何事），
所以这个脚本可以直接在升级前的数据库副本上演练。
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path

from .conversation_identity import (
    ensure_conversation, peer_of as private_peer_of, private_peer_ids, private_sender_name, valid_peer_name,
)
from .db import Database
from .runtime_paths import DATA_DIR

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SOURCE_DIR = DATA_DIR / "import" / "kefu-18080"
DEFAULT_TARGET_DB = DATA_DIR / "app.db"
DEFAULT_MEDIA_DIR = DATA_DIR / "media"
# 数据快照所在的目录，由命令行的 --source-dir 指定
SOURCE_DIR = DEFAULT_SOURCE_DIR

# 「侠客汇小二」账号：它在旧客服电脑（10.238.123.62）的微灵里 Client ID 是 3，
# 微灵的 HTTP 端口是 18160（从那台电脑的注册表里只读确认过，不是 SCRM 的 18080）
ACCOUNT_IP = "10.238.123.62"
ACCOUNT_CLIENT_ID = 3
ACCOUNT_HTTP_PORT = 18160
ACCOUNT_USER_ID = "1688857682877325"
ACCOUNT_NAME = "侠客汇小二"
NODE_NAME = "旧客服电脑"

# 只导入这些开头的会话：R: 是企微群，S: 是企微私聊。
# C: / Y: 开头的是「已读上报」「被移出客服账号」这类系统通知，不是客户聊天
IMPORTED_CONVERSATION_PREFIXES = ("R:", "S:")

# 旧系统存成占位文字的消息，对应新系统的类型
PLACEHOLDER_TYPES = {
    "[图片]": "image", "[语音]": "voice", "[视频]": "video", "[文件]": "file",
    "[链接]": "link", "[表情包]": "emoji", "[小程序]": "link", "[名片]": "card",
    "[位置]": "location", "[转发消息]": "link", "[应用消息]": "app", "[聊天记录]": "link",
}


def ensure_account(target: sqlite3.Connection) -> tuple[int, int]:
    """找到或登记「侠客汇小二」账号，返回 (账号 ID, 新建的账号数)。

    按企微的稳定 ID 查找。新系统里已经有这个企微 ID 的账号时直接使用它，
    不改动它的登录状态和分组。没有时登记为未登录，并且不属于任何分组。
    """
    now = int(time.time())
    row = target.execute("SELECT id FROM accounts WHERE user_id = ?", (ACCOUNT_USER_ID,)).fetchone()
    if row:
        return int(row["id"]), 0
    if target.execute("SELECT 1 FROM nodes WHERE ip = ?", (ACCOUNT_IP,)).fetchone() is None:
        target.execute("INSERT INTO nodes (ip, name, created_at, last_seen_at) VALUES (?, ?, ?, ?)",
                       (ACCOUNT_IP, NODE_NAME, now, now))
    target.execute(
        "INSERT INTO accounts (node_ip, client_id, user_id, username, http_port, logged_in, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
        (ACCOUNT_IP, ACCOUNT_CLIENT_ID, ACCOUNT_USER_ID, ACCOUNT_NAME, ACCOUNT_HTTP_PORT, now, now),
    )
    return int(target.execute("SELECT id FROM accounts WHERE user_id = ?", (ACCOUNT_USER_ID,)).fetchone()["id"]), 1


def peer_of(conversation_ref: str, self_id: str) -> str:
    return private_peer_of(conversation_ref, self_id) or ""


def source_images(source: sqlite3.Connection) -> dict[str, str]:
    """这个账号已下载完成的图片：{消息 ID: 本机快照里的图片文件}。

    客户发来的图在 media/images 下，客服发出的图在 uploads/manual_reply 下，两类都算。
    只认快照目录里实际存在的文件；一条消息对应多张图时取排在最前面的一张。
    """
    files: dict[str, str] = {}
    for row in source.execute(
            "SELECT message_id, file_path FROM media_files WHERE account_id = ? AND media_type = 'image' "
            "AND download_status = 'completed' ORDER BY id", (ACCOUNT_USER_ID,)):
        parts = (row["file_path"] or "").replace("\\", "/").split("/")
        local = None
        for key in ("media", "uploads"):
            if key in parts:
                local = SOURCE_DIR.joinpath(*parts[parts.index(key):])
                break
        if local and local.is_file() and str(row["message_id"]) not in files:
            files[str(row["message_id"])] = str(local)
    return files


def imported_message_type(old_type: str, content: str) -> str:
    """把旧系统的消息类型换成新系统的。

    新系统按类型决定怎么显示：text 和 rich_text 显示正文，image 显示图片，其他类型显示「[类型]」。
    旧系统把文字以外的消息大多标成 non_text 或 non_text_<数字>，具体是什么写在 content 里。
    """
    text = (content or "").strip()
    if old_type in ("text", "rich_text", "image", "voice", "video", "file"):
        return old_type
    if text in PLACEHOLDER_TYPES:
        return PLACEHOLDER_TYPES[text]
    if text and not (text.startswith("[") and text.endswith("]")):
        return "text"
    return "other"


def copy_image(local: str, message_id: str, media_dir: Path, account_id: int) -> str:
    """把快照里的图片放进新系统的图片目录，返回文件名。

    文件名带上账号 ID：不同账号可能收到同一条消息（同一个消息 ID），各自要保留自己的那份。
    """
    name = f"{account_id}-{message_id}{Path(local).suffix.lower()}"
    destination = media_dir / name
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
    return name


# 演练时为 True：图片用硬链接，不复制
LINK_MEDIA = False


def import_data(target: sqlite3.Connection, source: sqlite3.Connection, account_id: int,
                media_dir: Path) -> dict[str, int]:
    """导入会话、消息、群成员和图片，返回各类新增的数量。"""
    counts = {"conversations": 0, "shared": 0, "repeated": 0, "messages": 0, "in": 0, "out": 0, "images": 0,
              "image_missing": 0, "members": 0, "skipped_receipt": 0, "skipped_no_id": 0,
              "skipped_system_conversation": 0, "skipped_existing": 0, "empty": 0}
    account_ref = str(account_id)
    images = source_images(source)

    # 这个账号名下的会话。有些群会话的 account_id 是空的，但里面的消息属于这个账号，
    # 所以会话范围按「会话属于这个账号，或者它的消息属于这个账号」来确定
    conversation_ids = [row[0] for row in source.execute(
        "SELECT conversation_id FROM conversations WHERE account_id = ? "
        "UNION SELECT DISTINCT conversation_id FROM messages WHERE account_id = ?", (ACCOUNT_USER_ID, ACCOUNT_USER_ID))]
    conversations = {}
    for conversation_id in conversation_ids:
        row = source.execute("SELECT * FROM conversations WHERE conversation_id = ?", (conversation_id,)).fetchone()
        if row is not None:
            conversations[conversation_id] = row

    for conversation_id in sorted(conversations):
        conversation = conversations[conversation_id]
        if not conversation_id.startswith(IMPORTED_CONVERSATION_PREFIXES) or conversation["conversation_type"] not in ("group", "private"):
            counts["skipped_system_conversation"] += 1
            continue
        conversation_type = conversation["conversation_type"]
        display_name = ""
        if conversation_type == "group":
            display_name = (conversation["display_name"] or "").strip()
        # 群名不能用成员的 ID 顶替；私聊的名字等消息导入后再从对方发来的消息里取
        existing = target.execute("SELECT 1 FROM conversations WHERE account_id = ? AND wecom_conversation_id = ?",
                                  (account_ref, conversation_id)).fetchone()
        row = ensure_conversation(target, account_ref, conversation_id,
                                  client_id=conversation["client_id"] or ACCOUNT_CLIENT_ID,
                                  conversation_type=conversation_type, display_name=display_name,
                                  created_at=conversation["created_at"] or None)
        internal_id = row["conversation_id"]
        # 这次是不是新建的会话。会话的计数等确认它有消息、最终保留之后再累加：
        # 没有可导入消息的会话会先建出来再删掉，不算新增，也不算「之前导入过」
        is_new = existing is None

        for member in source.execute("SELECT * FROM group_members WHERE conversation_id = ?", (conversation_id,)):
            name = (member["room_nickname"] or member["name"] or "").strip()
            if name:
                counts["members"] += target.execute(
                    "INSERT OR IGNORE INTO group_members (conversation_id, user_id, name, updated_at) VALUES (?, ?, ?, ?)",
                    (internal_id, member["user_id"], name, member["updated_at"] or int(time.time())),
                ).rowcount

        inserted = 0
        for message in source.execute(
                "SELECT * FROM messages WHERE conversation_id = ? AND account_id = ? ORDER BY id",
                (conversation_id, ACCOUNT_USER_ID)):
            message_id = (message["message_id"] or "").strip()
            content = message["content"] or ""
            # 「已读上报」是企微的系统通知，不是聊天消息，不导入
            if (message["event_type"] == 11200 or content.strip() == "[已读上报]"):
                counts["skipped_receipt"] += 1
                continue
            if not message_id:
                counts["skipped_no_id"] += 1
                continue
            # 同一个账号下这条消息已经导入过，不再重复
            if target.execute("SELECT 1 FROM messages WHERE account_id = ? AND message_id = ?",
                              (account_ref, message_id)).fetchone():
                counts["skipped_existing"] += 1
                continue
            image_file = None
            local = images.get(message_id)
            if local:
                image_file = copy_image(local, message_id, media_dir, account_id)
                counts["images"] += 1
            message_type = imported_message_type(message["message_type"], content)
            if message_type == "image" and not image_file:
                counts["image_missing"] += 1
            target.execute(
                "INSERT INTO messages (message_id, conversation_id, account_id, client_id, conversation_type, sender_id, "
                "sender_name, receiver_id, content, content_type, message_type, event_type, direction, send_time, "
                "received_at, raw_json, image_file, mentions, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                (message_id, internal_id, account_ref,
                 message["client_id"] or conversation["client_id"] or ACCOUNT_CLIENT_ID,
                 conversation_type, message["sender_id"], message["sender_name"], message["receiver_id"],
                 content, message["content_type"], message_type, message["event_type"],
                 message["direction"], message["send_time"], message["received_at"] or message["created_at"],
                 message["raw_json"], image_file, message["created_at"] or message["received_at"]),
            )
            inserted += 1
            counts["messages"] += 1
            counts[message["direction"] if message["direction"] in ("in", "out") else "in"] += 1

        # 这个会话导入后一条消息都没有：不留在会话列表里。
        # 以后它真的来了消息，系统会自动重新建出这个会话
        if not target.execute("SELECT 1 FROM messages WHERE conversation_id = ?", (internal_id,)).fetchone():
            target.execute("DELETE FROM conversations WHERE conversation_id = ?", (internal_id,))
            counts["empty"] += 1
            continue
        # 会话最终保留了，在这里计数
        if is_new:
            counts["conversations"] += 1
            # 别的账号（自由市场运营、林森炫2号）已经在同一个企微群或私聊里有记录
            if target.execute("SELECT 1 FROM conversations WHERE wecom_conversation_id = ? AND conversation_id != ?",
                              (conversation_id, internal_id)).fetchone():
                counts["shared"] += 1
        else:
            counts["repeated"] += 1
        finish_conversation(target, internal_id, conversation_id, conversation_type, inserted, is_new,
                            account_id=account_ref)
    return counts


def finish_conversation(target: sqlite3.Connection, internal_id: str, wecom_id: str, conversation_type: str,
                        inserted: int, is_new: bool, *, account_id: int | str | None = None) -> None:
    """按新系统的规则补全一个导入完的会话：名称、最后一条消息、版本号、已读状态。

    inserted 是这次导入往这个会话里新增的消息数，is_new 表示这个会话是不是这次新建的。
    已存在的会话保留有效名称和已读状态（包括还没有查看时间、有现场未读的状态）；
    有新增的历史消息时版本号加一，摘要按真实的最近消息更新，但不覆盖比它更新的现场消息。
    """
    # 名称：群聊用群名；私聊只取已证实对端的有效入站昵称。
    row = target.execute(
        "SELECT c.display_name, c.account_id, a.user_id, a.username FROM conversations c "
        "JOIN accounts a ON a.id = c.account_id WHERE c.conversation_id = ? "
        "AND (? IS NULL OR c.account_id = ?)", (internal_id, account_id, account_id)).fetchone()
    if not row:
        return
    account_ref = row["account_id"]
    display_name = (row["display_name"] or "").strip()
    named = display_name and display_name != wecom_id
    if conversation_type == "private":
        peer_ids = private_peer_ids(wecom_id, row["user_id"])
        peer_id = next(iter(peer_ids)) if len(peer_ids) == 1 else ""
        named = display_name not in peer_ids and valid_peer_name(
            display_name, peer_id, row["user_id"], row["username"], wecom_id)
    if not named:
        if conversation_type == "private":
            name = ""
            if peer_ids:
                for sender in target.execute(
                        "SELECT sender_id, sender_name FROM messages WHERE account_id = ? AND conversation_id = ? "
                        "AND direction = 'in' ORDER BY id DESC", (account_ref, internal_id)):
                    name = private_sender_name(sender["sender_id"], sender["sender_name"], peer_ids,
                                               row["user_id"], row["username"], wecom_id)
                    if name:
                        break
            name = name or peer_id
        else:
            # 群名优先取这个账号自己收到的群消息里带的群名，其次沿用别的账号已经查到的群名
            name_row = target.execute(
                "SELECT json_extract(raw_json, '$.data.room_name') AS n FROM messages "
                "WHERE account_id = ? AND conversation_id = ? "
                "AND json_extract(raw_json, '$.data.room_name') != '' LIMIT 1", (account_ref, internal_id)).fetchone()
            name = (name_row["n"] or "").strip() if name_row else ""
            if not name:
                other = target.execute(
                    "SELECT display_name FROM conversations WHERE wecom_conversation_id = ? AND display_name != ? "
                    "AND display_name != '' LIMIT 1", (wecom_id, wecom_id)).fetchone()
                name = (other["display_name"] if other else "").strip()
        if name:
            target.execute("UPDATE conversations SET display_name = ? WHERE account_id = ? AND conversation_id = ?",
                           (name, account_ref, internal_id))

    # 有新增的历史消息时版本号加一，工作台据此重新读取这个会话的消息
    if inserted:
        target.execute(
            "UPDATE conversations SET message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ?",
            (internal_id,))
        # 最后一条消息：取这个会话里真实存在的最后一条，显示方式和工作台一致。
        # 新增的历史消息比会话现在的最后一条更早时（导入后这个会话已经来了新消息）不改摘要
        last = target.execute("SELECT content, message_type, received_at FROM messages WHERE conversation_id = ? "
                              "ORDER BY id DESC LIMIT 1", (internal_id,)).fetchone()
        target.execute(
            "UPDATE conversations SET last_message = ?, last_message_at = ?, updated_at = ? "
            "WHERE conversation_id = ? AND COALESCE(last_message_at, 0) <= ?",
            ((last[0] or "")[:200] or f"[{last[1] or '消息'}]", last[2], int(time.time()), internal_id, last[2]))

    # 迁移进来的都是以前处理过的历史消息，全部算已读：把「上次查看时间」设成这个会话所有消息里最晚的到达时间，
    # 之后新来的消息照常算未读。只对这次新建的会话设置；已存在的会话保留原来的查看状态，包括现场的未读。
    # 「最后一条是客户发来的」仍然算待回复，由工作台按最后一条消息的方向判断，这里不用改
    if is_new:
        target.execute(
            "UPDATE conversations SET last_read_at = (SELECT MAX(received_at) FROM messages WHERE conversation_id = ?) "
            "WHERE conversation_id = ?", (internal_id, internal_id))


def main() -> int:
    global SOURCE_DIR, LINK_MEDIA
    parser = argparse.ArgumentParser(description="把旧客服系统里「侠客汇小二」账号的历史数据导入新系统")
    parser.add_argument("--source-dir", type=Path, default=DEFAULT_SOURCE_DIR,
                        help="数据快照目录，里面有 customer_service.db、media、uploads（默认 data/import/kefu-18080）")
    parser.add_argument("--target-db", type=Path, default=DEFAULT_TARGET_DB, help="要导入的数据库（默认 data/app.db）")
    parser.add_argument("--media-dir", type=Path, default=DEFAULT_MEDIA_DIR, help="图片存放目录（默认 data/media）")
    parser.add_argument("--link-media", action="store_true",
                        help="演练用：图片用硬链接指向快照里的原图，不复制。正式导入不要用")
    args = parser.parse_args()
    # Windows 的控制台默认不是 UTF-8，下面的统计里有中文；按 UTF-8 输出，重定向到文件时也是可读的
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    SOURCE_DIR = args.source_dir
    LINK_MEDIA = args.link_media
    source_path = SOURCE_DIR / "customer_service.db"
    if not source_path.is_file():
        print("找不到复制过来的数据库：", source_path)
        return 1
    # 先把目标数据库的结构升级成按账号区分的版本。全新的副本在这里建表，
    # 升级前的旧库在这里升级，已经升级过的库不做任何事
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
        account_id, created = ensure_account(target)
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
    print("「侠客汇小二」账号的 ID:", account_id, "（新建）" if created else "（已有）")
    # 会话数都按最终保留的会话统计：没有可导入消息的会话会先建出来再删掉，只计在「空会话」里
    print("新增会话（最终保留）:", counts["conversations"], "，其中和别的账号共用同一个企微会话的:", counts["shared"])
    print("之前已经导入过、这次保留的会话:", counts["repeated"])
    print("新增消息:", counts["messages"], "，客户发来的:", counts["in"], "，客服发出的:", counts["out"])
    print("新增图片:", counts["images"], "，图片消息在快照里没有可用原图的:", counts["image_missing"])
    print("新增群成员:", counts["members"])
    print("跳过「已读上报」:", counts["skipped_receipt"], "，没有消息 ID 的:", counts["skipped_no_id"])
    print("跳过系统会话（C: / Y:）:", counts["skipped_system_conversation"])
    print("这个账号已经导入过的消息:", counts["skipped_existing"])
    print("没有可导入的消息、未保留的空会话:", counts["empty"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
