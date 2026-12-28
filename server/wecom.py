"""微灵回调接收、账号查询，以及向微灵发送消息和下载图片。

回调请求体与旧系统一致：顶层 type、client、data。
来源 IP 识别接入电脑，client 识别该电脑上的企微账号。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import wave
from pathlib import Path
from typing import Any

from .conversation_identity import (
    canonical_conversation_type, ensure_conversation, find_conversation, peer_of as private_peer_of, private_peer_ids, private_sender_name,
    valid_peer_name, wecom_id_of_message,
)
from .db import Database, now_ts
from .runtime_paths import CODE_DIR, MEDIA_DIR, active_config, active_task, active_work

logger = logging.getLogger("qimu.wecom")

DEFAULT_WELING_PORT = 18160
PROBE_COMMAND = 11035
# 微灵和后端在同一台电脑时，回调的来源 IP 是本机地址之一
LOCAL_IPS = {"127.0.0.1", "localhost"}


def _local_ips() -> set[str]:
    """本机的全部 IPv4 地址，用于判断某个节点 IP 是否就是本机。"""
    ips = set(LOCAL_IPS)
    try:
        host = socket.gethostname()
        for info in socket.getaddrinfo(host, None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return ips


LOCAL_IPS = _local_ips()

# 不作为普通聊天消息处理的事件
EVENT_READ_RECEIPT = 11200
# 按用户 ID 查询联系人的名称
LOOKUP_USER_COMMAND = 11039
# 查询群成员列表
GROUP_MEMBERS_COMMAND = 11040
# 查询账号所在的群列表（带群名）
GROUP_LIST_COMMAND = 11038
# 在群里发文字并 @ 成员
SEND_AT_COMMAND = 11069
# 客户发来图片/视频/语音时的事件类型
EVENT_IMAGE = 11042
EVENT_VIDEO = 11043
EVENT_VOICE = 11044
IMAGE_CONTENT_TYPES = {14, 101, 123}
VIDEO_CONTENT_TYPES = {23, 103}
VOICE_CONTENT_TYPES = {16}


def parse_event(raw: bytes) -> dict[str, Any] | None:
    """解析回调请求体，兼容 gb18030 编码和整体再编码成一层的 JSON 字符串。"""
    text = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return None
    try:
        event = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(event, str):
        try:
            event = json.loads(event)
        except json.JSONDecodeError:
            return None
    return event if isinstance(event, dict) else None


def normalize_time(value: Any) -> int | None:
    if not isinstance(value, (int, float)):
        return None
    # 大于这个值说明是毫秒时间戳
    if value > 9_999_999_999:
        return int(value / 1000)
    return int(value)


def client_id_of(event: dict[str, Any]) -> int | None:
    """回调对应的微灵 Client 编号；报文里没有时返回 None。"""
    value = event.get("client")
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def _add_notice_data(event: dict[str, Any]) -> dict[str, Any] | None:
    """与独立新好友流程共用完整通知识别，不把提到通知的普通文字算进来。"""
    data = event.get("data")
    if str(event.get("type", event.get("event_type"))) != "11041" or not isinstance(data, dict):
        return None
    from .new_friend_flow import is_add_notice
    return data if is_add_notice(data.get("content") or data.get("text_content")) else None


def extract_new_friend_notice(event: dict[str, Any], client_ip: str) -> dict[str, Any] | None:
    """单独提取私聊添加通知；不依赖功能开关、sender 或 is_self。"""
    data = _add_notice_data(event)
    if data is None:
        return None
    actual = str(data.get("conversation_id") or data.get("room_conversation_id") or "").strip()
    if not actual.startswith("S:") or canonical_conversation_type(data.get("conversation_type"), actual) != "private":
        return None
    content = str(data.get("content") or data.get("text_content") or "").strip()
    message_id = data.get("server_id") or data.get("local_id")
    time_fields = ("send_time", "timestamp", "time", "createTime", "create_time")
    if not message_id:
        # 回调可能没有消息 ID。只用通知本身的稳定字段，不使用接收时间或 Client 接入位置。
        # 保留原始时间精度；两个不同时间的通知不能因为正文相同就合并。
        times = [{key: source[key] for key in time_fields if source.get(key) is not None}
                 for source in (data, event)]
        identity = json.dumps([actual, content, times], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        message_id = "new-friend-notice-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
    send_time = normalize_time(next((data[key] for key in time_fields if data.get(key)), None))
    if send_time is None:
        send_time = normalize_time(next((event[key] for key in time_fields if event.get(key)), None))
    return {
        "message_id": str(message_id), "conversation_id": actual,
        "client_id": client_id_of(event) or 1, "conversation_type": "private",
        "sender_id": str(data.get("sender") or ""), "sender_name": "",
        "receiver_id": str(data.get("receiver") or ""), "content": content,
        "content_type": None, "message_type": "new_friend_notice", "event_type": 11041,
        "direction": "system", "send_time": send_time,
        "raw_json": json.dumps(event, ensure_ascii=False), "client_ip": client_ip,
    }


def is_system_event(event: dict[str, Any]) -> bool:
    """判断已读上报、会话状态提醒、联系人验证通过等系统事件。

    添加好友通知单独保存为系统提示，其余系统事件只用来登记账号。
    """
    data = event.get("data")
    if not isinstance(data, dict):
        return True
    event_type = event.get("type", event.get("event_type"))
    content = str(data.get("content") or data.get("text_content") or "").strip()
    if event_type == EVENT_READ_RECEIPT:
        return True
    notice_data = _add_notice_data(event)
    if notice_data is not None:
        actual = str(data.get("conversation_id") or data.get("room_conversation_id") or "").strip()
        if actual.startswith("R:"):
            # 群里说出同样的完整文字仍然是普通聊天，不因系统类型字段被二次过滤。
            return False
        if actual.startswith("S:") and canonical_conversation_type(data.get("conversation_type"), actual) == "private":
            return True
    if data.get("message_type") == "text_control":
        return True
    # 企微自动发出的会话状态提醒，content_type 为 1011
    if str(data.get("content_type") or data.get("raw_type") or "") == "1011":
        return True
    if content == "我通过了你的联系人验证请求，现在我们可以开始聊天了":
        return True
    if str(data.get("appinfo") or "").startswith("add_openim_contact_delaywork_cmd5_verify_hello_"):
        return True
    return False


def extract_message(event: dict[str, Any], client_ip: str) -> dict[str, Any] | None:
    """从回调里取出一条聊天消息；系统消息返回 None。

    消息类型、方向和会话类型都直接读取微灵给出的字段，不靠数字猜测。
    """
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    if is_system_event(event):
        return None
    event_type = event.get("type", event.get("event_type"))
    content = data.get("content", data.get("text_content"))
    message_type = data.get("message_type")

    conversation_id = data.get("conversation_id") or data.get("room_conversation_id")
    sender = data.get("sender")
    if not conversation_id or not sender:
        return None

    message_id = data.get("server_id") or data.get("local_id")
    send_time = normalize_time(
        data.get("send_time") or data.get("timestamp") or data.get("time")
        or data.get("createTime") or data.get("create_time")
    )
    # is_self 直接标明这条消息是不是当前登录账号自己发出的
    is_self = data.get("is_self")
    direction = "out" if is_self is True else "in"

    content_type = data.get("content_type")
    try:
        content_type = int(content_type) if content_type is not None else None
    except (TypeError, ValueError):
        content_type = None
    media_kind = message_media_kind(content_type, event_type)
    if media_kind and not message_type:
        message_type = media_kind
    media = media_payload(data, media_kind) if media_kind else None

    return {
        "message_id": str(message_id) if message_id else None,
        "conversation_id": str(conversation_id),
        "client_id": int(event.get("client") or 1),
        "sender_id": str(sender),
        "sender_name": str(data.get("sender_name") or data.get("sender_nick") or ""),
        "receiver_id": str(data.get("receiver") or ""),
        "content": content if isinstance(content, str) else "",
        "content_type": content_type,
        "message_type": str(message_type or ""),
        "image": media if media_kind == "image" else None,
        "audio": media if media_kind == "voice" else None,
        "video": media if media_kind == "video" else None,
        # 群聊消息里 @ 的成员 ID。微灵的 at_list 里每一项是 {user_id, nickname}，这里只取 user_id
        "mentions": [str(item.get("user_id") or "") for item in data.get("at_list")
                     if isinstance(item, dict) and item.get("user_id")] if isinstance(data.get("at_list"), list) else None,
        # 有的回调报文会直接带上群名
        "room_name": next((str(data[key]).strip() for key in ("room_name", "conversation_name", "group_name")
                           if isinstance(data.get(key), str) and data[key].strip()), ""),
        "conversation_type": str(data.get("conversation_type") or ("group" if str(conversation_id).startswith("R:") else "private")),
        "event_type": int(event_type) if isinstance(event_type, int) else None,
        "send_time": send_time,
        "direction": direction,
        "raw_json": json.dumps(event, ensure_ascii=False),
        "client_ip": client_ip,
    }


def message_media_kind(content_type: Any, event_type: Any = None) -> str:
    try:
        event_type = int(event_type) if event_type is not None else None
    except (TypeError, ValueError):
        event_type = None
    try:
        content_type = int(content_type) if content_type is not None else None
    except (TypeError, ValueError):
        content_type = None
    if event_type == EVENT_VIDEO or content_type in VIDEO_CONTENT_TYPES:
        return "video"
    if event_type == EVENT_VOICE or content_type in VOICE_CONTENT_TYPES:
        return "voice"
    if event_type == EVENT_IMAGE or content_type in IMAGE_CONTENT_TYPES:
        return "image"
    return ""


def media_payload(data: dict[str, Any], media_kind: str) -> dict[str, Any] | None:
    """取出企微媒体的 CDN 描述；语音使用 c2c_cdn，图像/视频优先使用 cdn。"""
    if media_kind == "voice" and isinstance(data.get("c2c_cdn"), dict):
        return {"cdn_type": 2, "cdn": data["c2c_cdn"]}
    if isinstance(data.get("cdn"), dict):
        return {"cdn_type": data.get("cdn_type"), "cdn": data["cdn"]}
    items = data.get("image_list")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("cdn"), dict):
                return {"cdn_type": item.get("cdn_type") or data.get("cdn_type"), "cdn": item["cdn"]}
    return None


def first_cdn(data: dict[str, Any]) -> dict | None:
    payload = media_payload(data, "image")
    return payload["cdn"] if payload else None


def probe_account(client_id: int, node_ip: str = "127.0.0.1", http_port: int | None = None,
                  *, raise_on_error: bool = False) -> dict[str, str] | None:
    """查询登录账号；登录检测保留传输错误，避免把查询失败当作账号退出。"""
    try:
        result = exec_command(node_ip, client_id, PROBE_COMMAND, {}, http_port=http_port, timeout=4.0, get_data=True)
    except WelingError as exc:
        logger.info("微灵账号查询失败 node=%s port=%s client=%s: %s",
                    node_ip, http_port or DEFAULT_WELING_PORT, client_id, exc)
        if raise_on_error:
            raise
        return None
    info = result.get("data")
    if not isinstance(info, dict):
        return None
    user_id = str(info.get("user_id") or info.get("userId") or "").strip()
    if not user_id:
        return None
    return {
        "user_id": user_id,
        "username": next((str(info.get(key) or "").strip() for key in
                           ("username", "nickname", "name", "realname", "remark", "user_name", "display_name")
                           if str(info.get(key) or "").strip()), ""),
        "corp_name": next((str(info.get(key) or "").strip() for key in
                           ("corp_name", "corp", "company_name", "enterprise_name", "external_corp_name")
                           if str(info.get(key) or "").strip()), ""),
    }


def probe_account_connection(client_id: int, node_ip: str, http_port: int | None = None,
                             expected_user_id: str = "") -> tuple[dict[str, str] | None, int]:
    """验证命令接口及账号身份；旧端口失效时只回查默认接口，不采信回调端口。"""
    last_error = None
    answered = None
    for port in dict.fromkeys((http_port or DEFAULT_WELING_PORT, DEFAULT_WELING_PORT)):
        try:
            info = probe_account(client_id, node_ip, port, raise_on_error=True)
        except WelingError as exc:
            last_error = exc
            continue
        if info and (not expected_user_id or info["user_id"] == expected_user_id):
            return info, port
        answered = (info, port)
    if answered is not None:
        return answered
    raise last_error or WelingError("无法验证微灵账号命令接口")


# 登录状态每隔多久检测一次（秒）
LOGIN_CHECK_SECONDS = 30
_callback_account_checks: dict[tuple, float] = {}
# 失败冷却只复用同一位置、原身份、命令端口及回报身份的结果；身份冲突仍须阻止归入旧账号。
_callback_account_failures: dict[tuple, tuple[float, str]] = {}
_callback_account_checks_lock = threading.Lock()
_account_connection_locks: dict[tuple, threading.RLock] = {}


def account_connection_lock(db: Database, ip: str, client_id: int):
    with _callback_account_checks_lock:
        return _account_connection_locks.setdefault((str(db.path), ip, client_id), threading.RLock())


def check_login_status(db: Database) -> dict[str, int]:
    """主动检测每个账号的登录状态，返回 {已登录: 数量, 未登录: 数量}。

    收到回调会把账号标成已登录，但微灵断开、企微退出后不会有任何通知，
    所以定时向每台电脑上的微灵查询一次。明确查不到账号、或查到的不是登记的企微 ID
    （这个 Client 换成别的企微账号登录了），都算未登录。超时或接口错误同样标为未登录。
    """
    result = {1: 0, 0: 0}
    with active_work() as admitted:
        if not admitted:
            return result
        accounts = db.query_all(
            "SELECT id, node_ip, client_id, http_port, user_id, username, corp_name, logged_in "
            "FROM accounts WHERE client_id > 0")
    for account in accounts:
        logged_in = check_account_login(db, account)
        if logged_in is not None:
            result[logged_in] += 1
    return result


@active_task
def check_account_login(db: Database, account) -> int | None:
    """重新验证账号与命令端口；请求失败标为未登录，迟到结果不覆盖新状态。"""
    try:
        account = db.query_one("SELECT * FROM accounts WHERE id = ?", (int(account["id"]),))
        if account is None or int(account["client_id"]) <= 0:
            return None
        expected = (account["user_id"] or "").strip()
        try:
            info, command_port = probe_account_connection(
                int(account["client_id"]), account["node_ip"], account["http_port"], expected)
        except WelingError as exc:
            logger.warning("微灵登录检测请求失败，标记未登录 account=%s: %s", account["id"], exc)
            info, command_port = None, account["http_port"]
        if info and not expected:
            save_account_info(db, int(account["id"]), info, account["node_ip"], account["client_id"], command_port)
            return int(db.query_one("SELECT logged_in FROM accounts WHERE id = ?", (account["id"],))[0])
        verified = bool(info and info["user_id"] == expected)
        logged_in = int(verified)
        values = {"logged_in": logged_in, "login_status_override": None, "login_status_marked_at": None}
        if verified:
            values["http_port"] = command_port
            values.update({
                key: info[key] for key in ("username", "corp_name") if info[key]
            })
        if any(account[key] != value for key, value in values.items()):
            assignments = [f"{key} = ?" for key in values]
            from .account_status_notifications import observe_statuses
            with db.transaction() as connection:
                observed_at = now_ts()
                observe_statuses(connection, observed_at, [int(account["id"])])
                changed = connection.execute(
                    f"UPDATE accounts SET {', '.join(assignments)}, updated_at = ? "
                    "WHERE id = ? AND node_ip = ? AND client_id = ? AND user_id IS ? AND http_port IS ? "
                    "AND logged_in = ? AND updated_at = ? AND login_status_override IS ? "
                    "AND login_status_marked_at IS ? AND last_message_received_at IS ? "
                    "AND username IS ? AND corp_name IS ?",
                    (*values.values(), now_ts(), int(account["id"]), account["node_ip"],
                     account["client_id"], account["user_id"], account["http_port"],
                     account["logged_in"], account["updated_at"], account["login_status_override"],
                     account["login_status_marked_at"], account["last_message_received_at"],
                     account["username"], account["corp_name"])).rowcount
                if changed:
                    observe_statuses(connection, observed_at, [int(account["id"])])
            if not changed:
                return None
            if logged_in and account["http_port"] != command_port:
                logger.info("已验证并更新微灵命令端口 account=%s node=%s client=%s port=%s",
                            account["id"], account["node_ip"], account["client_id"], command_port)
            if bool(account["logged_in"]) != bool(logged_in):
                logger.info("账号登录状态变为 %s account=%s", "已登录" if logged_in else "未登录", account["id"])
        return logged_in
    except Exception as exc:
        logger.warning("检测登录状态失败，保留原状态 account=%s: %s", account["id"], exc)
        return None


def record_message_received(db: Database, account_id: int) -> None:
    """真实聊天回调证明消息通道可用；即使消息被去重，也恢复登录并更新时间。"""
    now = now_ts()
    from .account_status_notifications import observe_statuses
    with db.transaction() as connection:
        observe_statuses(connection, now, [account_id])
        connection.execute(
            "UPDATE accounts SET logged_in = 1, login_status_override = NULL, login_status_marked_at = NULL, "
            "last_message_received_at = ?, updated_at = ? WHERE id = ?", (now, now, account_id))
        observe_statuses(connection, now, [account_id])


def start_login_checks(db: Database) -> None:
    """启动后台任务：定时检测登录状态。微灵没有响应时不影响其他账号和主流程。"""
    def run() -> None:
        while True:
            time.sleep(LOGIN_CHECK_SECONDS)
            try:
                check_login_status(db)
            except Exception as exc:
                logger.warning("检测登录状态出错：%s", exc)

    threading.Thread(target=run, daemon=True, name="login-check").start()


def lookup_user(node_ip: str, client_id: int, user_id: str, *, http_port: int | None = None) -> dict[str, str] | None:
    """向微灵查询一个企微用户的名称。查询失败返回 None。"""
    try:
        result = exec_command(node_ip, client_id, LOOKUP_USER_COMMAND, {"user_id": user_id},
                              http_port=http_port, timeout=4.0, get_data=True)
    except WelingError as exc:
        logger.info("微灵联系人查询失败 user=%s: %s", user_id, exc)
        return None
    info = result.get("data")
    if not isinstance(info, dict) or str(info.get("user_id") or "") != user_id:
        return None
    # 有备注时显示备注，否则显示昵称；对方是外部联系人时带上企业名
    remark = str(info.get("remark") or "").strip()
    name = remark or str(info.get("name") or info.get("username") or info.get("nickname") or "").strip()
    corp = str(info.get("external_corp_name") or "").strip()
    return {
        "user_id": str(info["user_id"]).strip(),
        "name": f"{name}@{corp}" if name and corp and not remark else (name or user_id),
        "nickname": _user_nickname(info, user_id),
    }


def _user_nickname(info: dict, user_id: str, self_id: str = "", self_name: str = "") -> str:
    """只取企微原始昵称，不把备注、展示名或 ID 当作昵称。"""
    if str(info.get("user_id") or "") != user_id:
        return ""
    for key in ("username", "nickname"):
        value = info.get(key)
        if isinstance(value, str):
            name = valid_peer_name(value, user_id, self_id, self_name)
            if name:
                return name
    return ""


def lookup_user_nickname(node_ip: str, client_id: int, user_id: str, *, http_port: int | None = None,
                         self_id: str = "", self_name: str = "") -> str:
    """严格查询原始昵称；空昵称返回空串，查询失败或对方身份不符则抛错。"""
    result = exec_command(node_ip, client_id, LOOKUP_USER_COMMAND, {"user_id": user_id},
                          http_port=http_port, timeout=4.0, get_data=True)
    info = result.get("data") if isinstance(result, dict) else None
    if (not isinstance(info, dict) or str(info.get("user_id") or "") != user_id
            or info.get("error_code") not in (None, "", 0, "0")):
        raise WelingError("微灵联系人查询结果无效或用户身份不符")
    return _user_nickname(info, user_id, self_id, self_name)


def read_peer_nickname(account: dict, peer_id: str) -> str:
    """在会话所属账号的当前接入位置核对身份，再读取客户原始昵称。"""
    own_id = str(account.get("user_id") or "").strip()
    node_ip = str(account.get("node_ip") or "").strip()
    try:
        client_id = int(account.get("client_id") or 0)
    except (TypeError, ValueError):
        raise WelingError("客户昵称查询缺少有效的企微账号") from None
    if not own_id or own_id == peer_id or not node_ip or client_id <= 0:
        raise WelingError("客户昵称查询缺少有效的企微账号")
    result = exec_command(node_ip, client_id, PROBE_COMMAND, {}, http_port=account.get("http_port"),
                          timeout=4.0, get_data=True)
    info = result.get("data") if isinstance(result, dict) else None
    if (not isinstance(info, dict) or str(info.get("user_id") or info.get("userId") or "").strip() != own_id
            or info.get("error_code") not in (None, "", 0, "0")):
        raise WelingError("客户昵称查询时当前企微账号身份不符")
    own_name = str(info.get("username") or info.get("nickname") or info.get("name") or "").strip()
    name = lookup_user_nickname(node_ip, client_id, peer_id, http_port=account.get("http_port"),
                                self_id=own_id, self_name=own_name)
    return valid_peer_name(name, peer_id, own_id, account.get("username") or "")


class WelingError(Exception):
    """微灵返回了失败结果，或者无法连接。"""


def exec_command(node_ip: str, client_id: int, command: int, data: Any, *, http_port: int | None = None,
                 timeout: float = 10.0, raw: bool = False, get_data: bool = False):
    """调用某个节点上微灵的命令。

    get_data 为 True 时要求微灵返回查询结果（不带这个参数时微灵只回复“指令已发送”）；
    raw 为 True 时返回原始字节，用于下载图片。
    """
    if int(command) in (11029, 11030, 11058, SEND_AT_COMMAND):
        result = exec_send_command(node_ip, client_id, command, data, http_port=http_port,
                                   timeout=timeout, raw=raw, get_data=get_data)
        if result is None:
            raise WelingError("当前后端未生效，未执行微灵发送命令")
        return result
    return _exec_command(node_ip, client_id, command, data, http_port=http_port,
                         timeout=timeout, raw=raw, get_data=get_data)


@active_task
def exec_send_command(node_ip: str, client_id: int, command: int, data: Any, *, http_port: int | None = None,
                      timeout: float = 10.0, raw: bool = False, get_data: bool = False):
    """活动检查与真正的 HTTP 发送共用处理权，localhost 发送也不能绕过。"""
    return _exec_command(node_ip, client_id, command, data, http_port=http_port,
                         timeout=timeout, raw=raw, get_data=get_data)


def _exec_command(node_ip: str, client_id: int, command: int, data: Any, *, http_port: int | None = None,
                  timeout: float = 10.0, raw: bool = False, get_data: bool = False):
    # 微灵和后端在同一台电脑时走本机；其他电脑走它的局域网 IP
    host = "127.0.0.1" if node_ip in LOCAL_IPS else node_ip
    endpoint = f"http://{host}:{http_port or DEFAULT_WELING_PORT}/api/client/ExecCommand"
    payload = {"client": int(client_id), "type": int(command), "data": data}
    if get_data:
        payload["getData"] = True
    payload = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        endpoint, data=payload, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json, */*"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except OSError as exc:
        raise WelingError(f"无法连接微灵：{exc}") from exc
    if raw:
        return body
    try:
        result = json.loads(body.decode("utf-8-sig", errors="replace"))
    except ValueError:
        # 微灵偶尔返回非 JSON 内容；旧系统把它当作成功，这里保持一致
        return {"raw": body.decode("utf-8", errors="replace")}
    if result.get("code") not in (None, "", 0, "0", 200, "200"):
        message = result.get("msg") or result.get("message") or result.get("error") or result.get("code")
        raise WelingError(f"微灵返回失败：{message}")
    return result


def send_text(node_ip: str, client_id: int, conversation_id: str, content: str, http_port: int | None = None) -> dict:
    """发送一条文字消息。返回微灵的响应。"""
    return exec_command(node_ip, client_id, 11029,
                        {"conversation_id": conversation_id, "content": content}, http_port=http_port)


def send_image(node_ip: str, client_id: int, conversation_id: str, file_path: str, http_port: int | None = None) -> dict:
    """发送一张图片。

    图片用本系统的局域网地址交给微灵：微灵在另一台电脑上，读不到本机的文件，
    所以给它一个地址，由它先下载到自己的电脑上再发送。
    file_path 是本系统 data/media 里的文件。
    """
    from .main import local_base_url
    name = Path(file_path).name
    url = f"{local_base_url()}/media/{urllib.parse.quote(name)}"
    return exec_command(node_ip, client_id, 11030,
                        {"conversation_id": conversation_id, "url": url},
                        http_port=http_port, timeout=30.0)


def group_members(node_ip: str, client_id: int, conversation_id: str,
                  http_port: int | None = None) -> list[dict[str, str]]:
    """查询一个群的全部成员，返回 user_id 和显示名。查询失败时抛出 WelingError。"""
    members: list[dict[str, str]] = []
    seen: set[str] = set()
    page_num = 1
    while page_num <= 1000:
        result = exec_command(node_ip, client_id, GROUP_MEMBERS_COMMAND,
                              {"conversation_id": conversation_id, "page_num": page_num, "page_size": 100},
                              http_port=http_port, timeout=15.0, get_data=True)
        data = result.get("data")
        data = data if isinstance(data, dict) else {}
        for member in data.get("member_list") or []:
            if not isinstance(member, dict):
                continue
            user_id = str(member.get("user_id") or "").strip()
            if not user_id or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", user_id) is None or user_id in seen:
                continue
            seen.add(user_id)
            # 群内昵称优先，其次是备注、昵称
            name = (str(member.get("room_nickname") or "").strip() or str(member.get("remark") or "").strip()
                    or str(member.get("username") or member.get("nickname") or member.get("name") or "").strip())
            members.append({"userId": user_id, "name": name or user_id})
        total_page = data.get("total_page")
        try:
            if total_page is not None and page_num >= int(total_page):
                break
        except (TypeError, ValueError):
            pass
        if not data.get("has_more"):
            break
        page_num += 1
    return members


def group_names(node_ip: str, client_id: int, http_port: int | None = None) -> dict[str, str]:
    """查询一个账号所在的全部群，返回 {群会话ID: 群名}。没有群名的群不在结果里。"""
    names: dict[str, str] = {}
    page_num = 1
    while page_num <= 1000:
        result = exec_command(node_ip, client_id, GROUP_LIST_COMMAND,
                              {"page_num": page_num, "page_size": 100}, http_port=http_port, timeout=15.0, get_data=True)
        data = result.get("data")
        data = data if isinstance(data, dict) else {}
        for room in data.get("room_list") or []:
            if not isinstance(room, dict):
                continue
            conversation_id = str(room.get("conversation_id") or "").strip()
            # 不同版本的微灵把群名放在不同的字段里
            name = next((str(room.get(key) or "").strip() for key in ("room_name", "nickname", "group_name", "name")
                         if str(room.get(key) or "").strip()), "")
            if conversation_id and name:
                names[conversation_id] = name
        if not data.get("has_more"):
            break
        page_num += 1
    return names


def send_text_with_mentions(node_ip: str, client_id: int, conversation_id: str, content: str,
                            at_list: list[str], http_port: int | None = None) -> dict:
    """在群里发一条文字并 @ 指定成员。正文和 @ 在同一条消息里发出。"""
    return exec_command(node_ip, client_id, SEND_AT_COMMAND,
                        {"conversation_id": conversation_id, "content": content, "at_list": at_list},
                        http_port=http_port)


def download_image(node_ip: str, client_id: int, cdn: dict, http_port: int | None = None) -> bytes:
    """让微灵下载客户发来的一张图片，返回图片字节。

    微灵 1.11.0 起只需要 file_id。报文里的 aes_key、url 等字段已经不再使用，
    微灵会在这些字段里放一段说明文字，传回去反而会出错。
    """
    command, data = 11170, {"file_id": str(cdn.get("file_id") or "")}
    if not data["file_id"]:
        raise WelingError("图片报文里没有 file_id，无法下载")
    body = exec_command(node_ip, client_id, command, data, http_port=http_port, timeout=30.0, raw=True)
    # 下载失败时微灵会返回一段 JSON 说明原因，而不是图片
    if body[:1] in (b"{", b"["):
        raise WelingError(f"下载图片失败：{body[:200].decode('utf-8', errors='replace')}")
    return body


def sniff_image_type(body: bytes) -> tuple[str, str]:
    """按文件头识别图片格式，返回 (扩展名, MIME 类型)。"""
    if body.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if body.startswith(b"\x89PNG"):
        return ".png", "image/png"
    if body.startswith(b"GIF8"):
        return ".gif", "image/gif"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return ".webp", "image/webp"
    raise WelingError("不是可识别的图片（支持 JPG、PNG、GIF、WebP）")


def sniff_media_type(body: bytes, media_kind: str) -> tuple[str, str]:
    """按文件头识别语音或视频格式，拒绝微灵返回的错误文本。"""
    if not body:
        raise WelingError(f"微灵返回了空的{media_kind}文件")
    if body[:1] in (b"{", b"["):
        raise WelingError(f"微灵下载{media_kind}失败：{body[:200].decode('utf-8', errors='replace')}")
    if body.startswith(b"#!SILK_V3") or body.startswith(b"\x02#!SILK_V3"):
        return ".silk", "audio/silk"
    if body.startswith(b"#!AMR"):
        return ".amr", "audio/amr"
    if body.startswith(b"OggS"):
        return (".ogv", "video/ogg") if media_kind == "video" else (".ogg", "audio/ogg")
    if body.startswith(b"\x1a\x45\xdf\xa3"):
        return (".webm", "video/webm") if media_kind == "video" else (".webm", "audio/webm")
    if body.startswith(b"RIFF") and body[8:12] == b"WAVE":
        return ".wav", "audio/wav"
    if body.startswith(b"ID3") or (len(body) >= 2 and body[0] == 0xFF and body[1] & 0xE0 == 0xE0):
        return ".mp3", "audio/mpeg"
    if len(body) >= 12 and body[4:8] == b"ftyp":
        return (".mp4", "video/mp4") if media_kind == "video" else (".m4a", "audio/mp4")
    if body.startswith(b"RIFF") and body[8:12] == b"AVI ":
        return ".avi", "video/x-msvideo"
    raise WelingError(f"微灵返回的{media_kind}格式无法识别")


def decode_silk(body: bytes) -> tuple[bytes, str, str]:
    """解码随发布包提供的 SILK 音频；没有解码器时保留原始文件。"""
    decoder = CODE_DIR / "silk_v3_decoder.exe"
    if not decoder.is_file():
        logger.warning("SILK 解码器不存在，保留原音频：%s", decoder)
        return body, ".silk", "audio/silk"
    with tempfile.TemporaryDirectory(prefix="qimu-silk-") as temp_name:
        source = Path(temp_name) / "voice.silk"
        target = Path(temp_name) / "voice.pcm"
        source.write_bytes(body)
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            result = subprocess.run(
                [str(decoder), str(source), str(target), "-Fs_API", "24000", "-quiet"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, check=False, creationflags=flags,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("SILK 解码失败，保留原音频：%s", type(exc).__name__)
            return body, ".silk", "audio/silk"
        if result.returncode != 0 or not target.is_file():
            logger.warning("SILK 解码失败，保留原音频 returncode=%s", result.returncode)
            return body, ".silk", "audio/silk"
        output = Path(temp_name) / "voice.wav"
        with wave.open(str(output), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(24000)
            wav.writeframes(target.read_bytes())
        return output.read_bytes(), ".wav", "audio/wav"


@active_task
def convert_saved_silk_audio(db: Database) -> int:
    """把本机已保存的 SILK 语音补转为浏览器可播放的 WAV，并同步消息版本。"""
    rows = db.query_all(
        "SELECT id, conversation_id, audio_file FROM messages "
        "WHERE message_type = 'voice' AND audio_file IS NOT NULL AND audio_file LIKE '%.silk'"
    )
    converted = 0
    for row in rows:
        source = MEDIA_DIR / Path(row["audio_file"]).name
        if not source.is_file():
            continue
        body, extension, _ = decode_silk(source.read_bytes())
        if extension != ".wav":
            continue
        destination = source.with_suffix(".wav")
        temporary = destination.with_suffix(".wav.tmp")
        temporary.write_bytes(body)
        os.replace(temporary, destination)
        with db.connection() as connection:
            cursor = connection.execute(
                "UPDATE messages SET audio_file = ? WHERE id = ? AND audio_file = ?",
                (destination.name, row["id"], row["audio_file"]),
            )
            if cursor.rowcount:
                connection.execute(
                    "UPDATE conversations SET updated_at = ?, "
                    "message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ?",
                    (now_ts(), row["conversation_id"]),
                )
                converted += 1
    if rows:
        logger.info("SILK 语音转换完成 converted=%s total=%s", converted, len(rows))
    return converted


def download_remote_media(node_ip: str, client_id: int, media: dict[str, Any], media_kind: str,
                          http_port: int | None = None) -> tuple[bytes, str, str]:
    """按微灵 CDN 类型下载语音或视频，返回字节、扩展名和 MIME。"""
    cdn = media.get("cdn") if isinstance(media.get("cdn"), dict) else {}
    try:
        cdn_type = int(media.get("cdn_type") or 0)
    except (TypeError, ValueError):
        cdn_type = 0
    if cdn_type == 1:
        url = str(cdn.get("url") or "").strip()
        if not url:
            raise WelingError(f"{media_kind} CDN 中没有 url")
        command, data = 11171, {
            "url": url,
            "auth_key": str(cdn.get("auth_key") or ""),
            "aes_key": str(cdn.get("aes_key") or ""),
            "size": int(cdn.get("size") or 0),
            "download_type": 2 if media_kind == "video" else 3,
            "save_path": "",
        }
    elif cdn_type == 2:
        file_id = str(cdn.get("file_id") or "").strip()
        if not file_id:
            raise WelingError(f"{media_kind} CDN 中没有 file_id")
        command, data = 11170, {
            "aes_key": str(cdn.get("aes_key") or ""),
            "file_id": file_id,
            "file_size": int(cdn.get("size") or cdn.get("file_size") or 0),
            "file_type": 4 if media_kind == "video" else 5,
            "save_path": "",
        }
    else:
        raise WelingError(f"不支持的{media_kind} CDN 类型：{cdn_type}")
    body = exec_command(node_ip, client_id, command, data, http_port=http_port, timeout=30.0, raw=True)
    extension, content_type = sniff_media_type(body, media_kind)
    if media_kind == "voice" and content_type == "audio/silk":
        body, extension, content_type = decode_silk(body)
    return body, extension, content_type


def ensure_node(db: Database, ip: str) -> None:
    now = now_ts()
    db.execute(
        "INSERT INTO nodes (ip, name, created_at, last_seen_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(ip) DO UPDATE SET last_seen_at = excluded.last_seen_at",
        (ip, f"电脑 {ip}", now, now),
    )


def ensure_account(db: Database, ip: str, client_id: int, http_port: int | None = None,
                   *, reported_user_id: str = "", real_chat: bool = False) -> int:
    """稳定身份的真实聊天立即入库；新位置和身份冲突仍在同位置锁内核实。"""
    with account_connection_lock(db, ip, client_id):
        return _ensure_account(db, ip, client_id, http_port, reported_user_id, real_chat=real_chat)


def _ensure_account(db: Database, ip: str, client_id: int, http_port: int | None,
                    reported_user_id: str, *, real_chat: bool = False) -> int:
    """验证回调接入位置，再按稳定账号 ID 同步当前 IP、Client 和命令端口。"""
    row = db.query_one(
        "SELECT id, user_id, logged_in, http_port FROM accounts WHERE node_ip = ? AND client_id = ?", (ip, client_id))
    if row is None:
        now = now_ts()
        db.execute(
            "INSERT OR IGNORE INTO accounts (node_ip, client_id, http_port, logged_in, created_at, updated_at) "
            "VALUES (?, ?, ?, 0, ?, ?)", (ip, client_id, http_port, now, now))
        row = db.query_one(
            "SELECT id, user_id, logged_in, http_port FROM accounts WHERE node_ip = ? AND client_id = ?", (ip, client_id))
    account_id = int(row["id"])
    key = (str(db.path), ip, client_id, row["user_id"], row["http_port"])
    failure_key = (*key, account_id, reported_user_id)
    checked_at = time.monotonic()
    with _callback_account_checks_lock:
        failure = _callback_account_failures.get(failure_key)
        if failure is not None and checked_at >= failure[0]:
            _callback_account_failures.pop(failure_key, None)
            failure = None
    # 已观察到身份冲突的回调在冷却内仍拒绝，不能用后续同内容回放绕过核对。
    if failure is not None and failure[1]:
        raise WelingError(failure[1])
    # 该位置已核实过稳定身份，真实聊天又明确报告相同账号；登录恢复仍由主回调原路径登记。
    # 缺少回报身份时不走此路径，继续按周期核实，30 秒登录检测也保持原规则。
    if real_chat and row["user_id"] and reported_user_id == row["user_id"]:
        return account_id
    if failure is not None:
        return account_id
    if row["user_id"] and row["logged_in"] and (not reported_user_id or reported_user_id == row["user_id"]):
        with _callback_account_checks_lock:
            previous = _callback_account_checks.get(key)
            if previous is not None and checked_at - previous < LOGIN_CHECK_SECONDS:
                return account_id

    def remember_failure(error: str = "") -> None:
        with _callback_account_checks_lock:
            expired = [item for item, value in _callback_account_failures.items() if value[0] <= checked_at]
            for item in expired:
                _callback_account_failures.pop(item, None)
            _callback_account_failures[failure_key] = (time.monotonic() + LOGIN_CHECK_SECONDS, error)

    try:
        expected = reported_user_id or row["user_id"] or ""
        info, command_port = probe_account_connection(client_id, ip, row["http_port"], expected)
    except WelingError as exc:
        logger.warning("回调账号连接验证失败，保留原配置 node=%s client=%s account=%s: %s",
                       ip, client_id, account_id, exc)
        conflict = bool(reported_user_id and row["user_id"] and reported_user_id != row["user_id"])
        remember_failure(str(exc) if conflict else "")
        if conflict:
            raise
        return account_id
    if info is None:
        conflict = bool(reported_user_id and row["user_id"] and reported_user_id != row["user_id"])
        error = "新登录账号尚未通过微灵验证，暂不归入旧账号" if conflict else ""
        remember_failure(error)
        if error:
            raise WelingError(error)
        return account_id
    if reported_user_id and info["user_id"] != reported_user_id:
        error = "回调账号与微灵当前 Client 的身份不符，等待重新确认"
        remember_failure(error)
        raise WelingError(error)
    if row["user_id"] and info["user_id"] != row["user_id"] and not reported_user_id:
        error = "Client 身份已变化，需要回调账号信息验证后重新绑定"
        remember_failure(error)
        raise WelingError(error)
    verified_id = save_account_info(db, account_id, info, ip, client_id, command_port)
    with _callback_account_checks_lock:
        _callback_account_failures.pop(failure_key, None)
        _callback_account_checks[(str(db.path), ip, client_id, info["user_id"], command_port)] = time.monotonic()
    return verified_id


def save_account_info(db: Database, account_id: int, info: dict[str, str], ip: str,
                      client_id: int, http_port: int | None = None) -> int:
    """保存已验证的身份及连接；同账号换位置时保留原有历史和设置。"""
    from .account_status_notifications import observe_statuses
    now = now_ts()
    # 身份与目标账号都在写事务内重新确认，避免并发登记生成同一身份的重复记录。
    connection = db.connect()
    foreign_keys_on = connection.execute("PRAGMA foreign_keys").fetchone()[0]
    if foreign_keys_on:
        connection.execute("PRAGMA foreign_keys = OFF")
    connection.isolation_level = None
    try:
        connection.execute("BEGIN IMMEDIATE")
        source = connection.execute(
            "SELECT user_id, node_ip, client_id FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if source is None or source["node_ip"] != ip or int(source["client_id"]) != int(client_id):
            raise WelingError("账号接入位置已改变，丢弃本次过期查询结果")
        observe_statuses(connection, now, [account_id])
        existing = connection.execute(
            "SELECT id FROM accounts WHERE user_id = ? AND id != ?", (info["user_id"], account_id)).fetchone()
        migrated = False
        if source["user_id"] and source["user_id"] != info["user_id"]:
            # Client 被另一个账号接管时，旧账号只解除连接，不移动它的聊天和分组。
            # 非正 Client 表示历史账号已无活动绑定，后台不会再向这个 Client 发查询。
            connection.execute(
                "UPDATE accounts SET client_id = -id, logged_in = 0, login_status_override = NULL, "
                "login_status_marked_at = NULL, updated_at = ? WHERE id = ?", (now, account_id))
            if existing:
                keep_id = int(existing["id"])
            else:
                cursor = connection.execute(
                    "INSERT INTO accounts (node_ip, client_id, user_id, logged_in, created_at, updated_at) "
                    "VALUES (?, ?, ?, 0, ?, ?)", (ip, client_id, info["user_id"], now, now))
                keep_id = cursor.lastrowid
        else:
            keep_id = int(existing["id"]) if existing else account_id
            if keep_id != account_id:
                merge_temporary_account(connection, account_id, keep_id)
                migrated = True
        current = connection.execute(
            "SELECT username, corp_name FROM accounts WHERE id = ?", (keep_id,)
        ).fetchone()
        username = info["username"] or (current["username"] if current else "")
        corp_name = info["corp_name"] or (current["corp_name"] if current else "")
        observe_statuses(connection, now, [keep_id])
        connection.execute(
            "UPDATE accounts SET user_id = ?, username = ?, corp_name = ?, node_ip = ?, client_id = ?, "
            "http_port = ?, logged_in = 1, login_status_override = NULL, login_status_marked_at = NULL, "
            "updated_at = ? WHERE id = ?",
            (info["user_id"], username, corp_name, ip, client_id, http_port or DEFAULT_WELING_PORT, now, keep_id),
        )
        observe_statuses(connection, now, [keep_id, account_id])
        # 稳定账号只更新连接和资料，不扫描整库；只有迁移过会话/消息引用才核对外键。
        if migrated:
            problems = connection.execute("PRAGMA foreign_key_check").fetchall()
            if problems:
                raise RuntimeError(f"合并账号后外键检查未通过，共 {len(problems)} 处")
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.isolation_level = ""
        if foreign_keys_on:
            connection.execute("PRAGMA foreign_keys = ON")
        connection.close()
    return keep_id


# 合并账号时，这些表用 (conversation_id, account_id) 引用会话
BATCH_TABLES = ("sku_batches", "notify_batches", "join_guide_sends")


def merge_temporary_account(connection, temporary_id: int, keep_id: int) -> None:
    """把一个还没有稳定 ID 的临时账号的会话和消息，并到同一个企微账号已有的记录上。

    由 ensure_account 在事务里调用，这里不提交也不回滚。调用前应当已经关掉外键检查：
    会话和它的消息要一起改账号，两个表先后改动的那一瞬间外键是对不上的，全部改完后再检查。

    会话按「账号 + 真实会话 ID」区分。临时账号下的每个真实会话：
    - 已有账号下还没有它：会话、消息和各种引用整体改成已有账号的；
    - 已有账号下已经有了：把消息挪到已有的那行会话上，删掉临时账号下的这一行。
      同一个账号里重复的消息（按 message_id）不保留，引用这些消息的记录改指向留下来的那一条。

    合并后，两边都有记录的会话按实际的消息重新计算最后一条消息，版本号加一，让工作台重新读取。
    """
    temporary_ref, keep_ref = str(temporary_id), str(keep_id)
    connection.execute(
        "UPDATE accounts SET last_message_received_at = NULLIF(MAX(COALESCE(last_message_received_at, 0), "
        "COALESCE((SELECT last_message_received_at FROM accounts WHERE id = ?), 0)), 0), "
        "avatar_alias = COALESCE(NULLIF(avatar_alias, ''), "
        "(SELECT avatar_alias FROM accounts WHERE id = ?)) WHERE id = ?",
        (temporary_id, temporary_id, keep_id))

    def move_references(source: str, target: str) -> None:
        """把各种批次记录从一条会话改指向另一条。

        读表发消息的进度（table_send_progress）不在这里改：它的 conversation_id 记的是表里填的
        企微实际发送目标（群 ID 或私聊 ID），不是内部会话标识，合并账号不改变发送目标。
        """
        for table in BATCH_TABLES:
            connection.execute(
                f"UPDATE {table} SET conversation_id = ?, account_id = ? WHERE conversation_id = ?",
                (target, keep_id, source))

    # 1. 两边都有记录的真实会话：消息并入已有的那行会话
    merged = []
    for row in connection.execute(
            "SELECT conversation_id FROM conversations WHERE account_id = ? ORDER BY created_at, conversation_id",
            (temporary_ref,)).fetchall():
        source = row["conversation_id"]
        target = find_conversation(connection, keep_ref, connection.execute(
            "SELECT wecom_conversation_id FROM conversations WHERE conversation_id = ?", (source,)).fetchone()[0])
        if target is None:
            continue
        target_id = target["conversation_id"]
        # 进群指引的登记指向一条欢迎语（messages 的行号）。临时会话里的欢迎语如果和目标会话里的
        # 某条消息是同一条（message_id 相同），登记改指向留下来的那一行，然后才删除重复的消息
        for send in connection.execute(
                "SELECT s.id AS send_id, s.welcome_message_id, m.message_id FROM join_guide_sends s "
                "JOIN messages m ON m.id = s.welcome_message_id WHERE s.conversation_id = ?",
                (source,)).fetchall():
            kept = connection.execute(
                "SELECT id FROM messages WHERE conversation_id = ? AND message_id = ?", (target_id, send["message_id"])
            ).fetchone()
            if kept:
                connection.execute("UPDATE join_guide_sends SET welcome_message_id = ? WHERE id = ?",
                                   (kept["id"], send["send_id"]))
        # 先归并持久任务，再删除重复消息，保留尚未完成的功能登记。
        from .message_dispatch import merge_message_tasks
        for duplicate in connection.execute(
                "SELECT s.id AS source_id, t.id AS target_id FROM messages s "
                "JOIN messages t ON t.message_id = s.message_id AND t.conversation_id = ? "
                "WHERE s.conversation_id = ?", (target_id, source)).fetchall():
            merge_message_tasks(connection, duplicate["source_id"], duplicate["target_id"])
            for send in connection.execute(
                    "SELECT id, payload FROM join_guide_sends WHERE payload != ''").fetchall():
                payload = json.loads(send["payload"])
                if payload.get("message_row_id") == duplicate["source_id"]:
                    payload["message_row_id"] = duplicate["target_id"]
                    connection.execute("UPDATE join_guide_sends SET payload = ? WHERE id = ?",
                                       (json.dumps(payload, ensure_ascii=False), send["id"]))
        # 临时会话里和目标会话重复的消息不保留
        connection.execute(
            "DELETE FROM messages WHERE conversation_id = ? AND message_id IN "
            "(SELECT message_id FROM messages WHERE conversation_id = ?)", (source, target_id))
        connection.execute(
            "UPDATE messages SET conversation_id = ?, account_id = ? WHERE conversation_id = ?",
            (target_id, keep_ref, source))
        # 欢迎语已经被去掉的登记没有意义了，删掉；客户下次再问时按新的欢迎语重新判断
        connection.execute(
            "DELETE FROM join_guide_sends WHERE conversation_id = ? AND NOT EXISTS ("
            "SELECT 1 FROM messages m WHERE m.id = join_guide_sends.welcome_message_id)", (source,))
        # 同次咨询合并时保留已发进度和不确定状态，避免覆盖后重新发图。
        for send in connection.execute(
                "SELECT s.id, s.sent_count, s.state, s.payload, t.sent_count AS target_count, "
                "t.state AS target_state, t.payload AS target_payload FROM join_guide_sends s "
                "JOIN join_guide_sends t ON t.welcome_message_id = s.welcome_message_id "
                "AND t.conversation_id = ? WHERE s.conversation_id = ?", (target_id, source)).fetchall():
            states = {send["state"], send["target_state"]}
            if states & {"sending", "needs_review"}:
                state = "needs_review"
            elif "done" in states:
                state = "done"
            elif "failed" in states:
                state = "failed"
            else:
                state = send["state"]
            connection.execute(
                "UPDATE join_guide_sends SET sent_count = ?, state = ?, payload = ? WHERE id = ?",
                (max(send["sent_count"], send["target_count"]), state,
                 send["payload"] or send["target_payload"], send["id"]))
        # 两条会话上的同一次咨询只保留一条登记
        connection.execute(
            "DELETE FROM join_guide_sends WHERE conversation_id = ? AND welcome_message_id IN ("
            "SELECT welcome_message_id FROM join_guide_sends WHERE conversation_id = ?)", (target_id, source))
        move_references(source, target_id)
        # 群成员缓存：已有的会话还没有时接过临时会话的，有则丢掉临时会话的那份
        if not connection.execute("SELECT 1 FROM group_members WHERE conversation_id = ?", (target_id,)).fetchone():
            connection.execute("UPDATE group_members SET conversation_id = ? WHERE conversation_id = ?", (target_id, source))
        else:
            connection.execute("DELETE FROM group_members WHERE conversation_id = ?", (source,))
        suggestion = connection.execute(
            "SELECT c.suggestion_message_id, m.id AS message_row_id FROM conversations c "
            "JOIN messages m ON m.conversation_id = ? AND m.message_id = c.suggestion_message_id "
            "WHERE c.conversation_id = ? AND c.suggestion_status = 'pending'",
            (target_id, source)).fetchone()
        if suggestion:
            current = connection.execute(
                "SELECT m.id FROM conversations c JOIN messages m "
                "ON m.conversation_id = c.conversation_id AND m.message_id = c.suggestion_message_id "
                "WHERE c.conversation_id = ?", (target_id,)).fetchone()
            if current is None or suggestion["message_row_id"] > current["id"]:
                connection.execute(
                    "UPDATE conversations SET suggestion_status = 'pending', suggestion_message_id = ?, "
                    "suggestion = '', suggestion_action = NULL, suggestion_images = NULL WHERE conversation_id = ?",
                    (suggestion["suggestion_message_id"], target_id))
        connection.execute("DELETE FROM conversations WHERE conversation_id = ?", (source,))
        merged.append(target_id)

    # 2. 只在临时账号下有的会话：整体改归属。会话和消息的账号必须一起改，所以在外键检查关闭时进行
    connection.execute("UPDATE messages SET account_id = ? WHERE account_id = ?", (keep_ref, temporary_ref))
    connection.execute("UPDATE conversations SET account_id = ? WHERE account_id = ?", (keep_ref, temporary_ref))
    for table in BATCH_TABLES:
        connection.execute(f"UPDATE {table} SET account_id = ? WHERE account_id = ?", (keep_id, temporary_id))
    connection.execute("UPDATE table_send_progress SET account_id = ? WHERE account_id = ?", (keep_id, temporary_id))

    # 3. 合并后两边都有消息的会话：按实际的消息重算摘要，版本号加一
    for conversation_id in merged:
        last = connection.execute(
            "SELECT content, message_type, received_at FROM messages WHERE conversation_id = ? "
            "ORDER BY id DESC LIMIT 1", (conversation_id,)).fetchone()
        connection.execute(
            "UPDATE conversations SET last_message = ?, last_message_at = ?, updated_at = ?, "
            "message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ?",
            ((last["content"] or "")[:200] or f"[{last['message_type'] or '消息'}]", last["received_at"], now_ts(),
             conversation_id))

    # 4. 账号自己的东西：快捷输入、分组归属、分组设置里为它指定的人
    connection.execute(
        "UPDATE accounts SET hide_group_unread = (SELECT hide_group_unread FROM accounts WHERE id = ?) "
        "WHERE id = ? AND hide_group_unread IS NULL", (temporary_id, keep_id))
    connection.execute(
        "UPDATE quick_inputs SET owner_id = ? WHERE owner_type = 'account' AND owner_id = ?",
        (keep_id, temporary_id))
    # 已有的账号还没有分组时，接过临时账号的分组；已经有分组时保持不变。一个账号只能属于一个分组
    connection.execute(
        "INSERT OR IGNORE INTO workspace_accounts (account_id, workspace_id, created_at) "
        "SELECT ?, workspace_id, created_at FROM workspace_accounts WHERE account_id = ?",
        (keep_id, temporary_id))
    connection.execute("DELETE FROM workspace_accounts WHERE account_id = ?", (temporary_id,))
    # 分组设置里按账号选择的人员，只转移到已有账号最终所属的分组。
    keep_workspace = connection.execute(
        "SELECT workspace_id FROM workspace_accounts WHERE account_id = ?", (keep_id,)).fetchone()
    for workspace in connection.execute("SELECT id, settings FROM workspaces WHERE settings IS NOT NULL").fetchall():
        settings = json.loads(workspace["settings"] or "{}")
        changed = False
        for key in ("notifyOwners", "newFriendMembers"):
            values = settings.get(key)
            if not isinstance(values, dict) or str(temporary_id) not in values:
                continue
            selected = values.pop(str(temporary_id))
            if keep_workspace and int(keep_workspace["workspace_id"]) == int(workspace["id"]):
                values.setdefault(str(keep_id), selected)
            settings[key] = values
            changed = True
        if changed:
            connection.execute("UPDATE workspaces SET settings = ? WHERE id = ?",
                               (json.dumps(settings, ensure_ascii=False), workspace["id"]))
    connection.execute("UPDATE account_status_alerts SET account_id = ? WHERE account_id = ?", (keep_id, temporary_id))
    connection.execute("DELETE FROM account_status_state WHERE account_id = ?", (temporary_id,))
    connection.execute("DELETE FROM accounts WHERE id = ?", (temporary_id,))
    if merged:
        logger.info("合并临时账号 %s 到账号 %s：%s 个会话两边都有记录，消息已并入", temporary_id, keep_id, len(merged))


def peer_of(conversation_id: str, self_id: str) -> str | None:
    return private_peer_of(conversation_id, self_id)


# 会话资料只在固定后台线程里补查。队列满时由持久会话的轮询补扫恢复，不阻塞消息回调。
METADATA_WORKERS = 4
METADATA_PENDING_LIMIT = 128
METADATA_RETRY_SECONDS = 60
METADATA_SCAN_SECONDS = 15
METADATA_SCAN_PAGE = 64
_metadata_queue = queue.Queue(maxsize=METADATA_PENDING_LIMIT)
_metadata_lock = threading.Lock()
_metadata_workers: list[threading.Thread] = []
_metadata_pending: set[tuple] = set()
_metadata_retry_after: dict[tuple, float] = {}
_metadata_monitors: set[str] = set()


def _metadata_generation():
    return (active_config().get("backend") or {}).get("activationId", "standalone")


def _account_location(account) -> tuple:
    return (int(account["id"]), account["user_id"], account["node_ip"],
            int(account["client_id"]), account["http_port"])


def _metadata_account(db: Database, account_id: int, expected: dict | None = None) -> dict | None:
    row = db.query_one(
        "SELECT id, user_id, username, node_ip, client_id, http_port FROM accounts WHERE id = ?", (account_id,))
    if row is None or not row["user_id"] or int(row["client_id"]) <= 0:
        return None
    account = dict(row)
    if expected is not None and _account_location(account) != _account_location(expected):
        return None
    return account


def _metadata_account_current(connection, account: dict) -> bool:
    current = connection.execute(
        "SELECT id, user_id, node_ip, client_id, http_port FROM accounts WHERE id = ?", (account["id"],)).fetchone()
    return current is not None and _account_location(current) == _account_location(account)


def _metadata_worker() -> None:
    while True:
        key, db, kind, account, conversation_id, generation = _metadata_queue.get()
        try:
            with active_work() as admitted:
                if (admitted and generation == _metadata_generation()
                        and _metadata_account(db, account["id"], account) is not None):
                    if kind == "group_names":
                        resolve_group_name(db, {"conversation_id": conversation_id}, account["id"],
                                           account["node_ip"], expected_account=account)
                    elif kind == "private_name":
                        resolve_private_name(db, conversation_id, account["id"], account["node_ip"],
                                             expected_account=account)
                    else:
                        cache_group_members(db, {"conversation_id": conversation_id, "account_id": account["id"]},
                                            account["node_ip"], expected_account=account)
        except Exception as exc:
            logger.warning("后台会话资料补查失败 kind=%s account=%s conversation=%s: %s",
                           kind, account["id"], conversation_id, exc)
        finally:
            with _metadata_lock:
                _metadata_pending.discard(key)
                # 空结果和失败也冷却；群列表未包含目标群时不会被每条回调重新触发。
                _metadata_retry_after[key] = time.monotonic() + METADATA_RETRY_SECONDS
            _metadata_queue.task_done()


def _enqueue_metadata(db: Database, kind: str, account: dict, conversation_id: str) -> bool:
    generation = _metadata_generation()
    target = "" if kind == "group_names" else conversation_id
    key = (str(db.path), generation, kind, *_account_location(account), target)
    with _metadata_lock:
        if key in _metadata_pending or time.monotonic() < _metadata_retry_after.get(key, 0):
            return False
        try:
            while len(_metadata_workers) < METADATA_WORKERS:
                worker = threading.Thread(target=_metadata_worker, daemon=True,
                                          name=f"conversation-metadata-{len(_metadata_workers) + 1}")
                worker.start()
                _metadata_workers.append(worker)
        except RuntimeError:
            logger.exception("会话资料后台线程暂时无法启动，将由轮询补扫重试")
            return False
        _metadata_pending.add(key)
        try:
            _metadata_queue.put_nowait((key, db, kind, dict(account), conversation_id, generation))
        except queue.Full:
            _metadata_pending.discard(key)
            return False
    return True


def _private_name_missing(conversation, account) -> bool:
    actual = conversation["wecom_conversation_id"]
    peers = private_peer_ids(actual, account["user_id"])
    peer_id = next(iter(peers)) if len(peers) == 1 else ""
    name = (conversation["display_name"] or "").strip()
    return bool(peers) and (name in peers or not valid_peer_name(
        name, peer_id, account["user_id"], account["username"], actual))


def _schedule_conversation_metadata(db: Database, conversation, account: dict,
                                    *, needs_members: bool | None = None) -> None:
    cid = conversation["conversation_id"]
    if conversation["conversation_type"] == "group":
        if not group_name_known(db, cid, conversation["wecom_conversation_id"], conversation["display_name"]):
            _enqueue_metadata(db, "group_names", account, cid)
        if needs_members is False or db.query_one(
                "SELECT 1 FROM group_members WHERE conversation_id = ? LIMIT 1", (cid,)):
            return
        if needs_members is None:
            needs_members = db.query_one(
                "SELECT 1 FROM messages WHERE conversation_id = ? AND mentions IS NOT NULL "
                "AND mentions NOT IN ('', '[]') LIMIT 1", (cid,)) is not None
        if needs_members:
            _enqueue_metadata(db, "group_members", account, cid)
    elif conversation["conversation_type"] == "private" and _private_name_missing(conversation, account):
        _enqueue_metadata(db, "private_name", account, cid)


def queue_conversation_metadata(db: Database, message: dict, account_id: int) -> None:
    """提交消息后只登记有限后台工作，不在回调中等待微灵。"""
    with active_work() as admitted:
        if not admitted:
            return
        account = _metadata_account(db, account_id)
        if account is None:
            return
        conversation = db.query_one(
            "SELECT conversation_id, account_id, conversation_type, wecom_conversation_id, display_name "
            "FROM conversations WHERE conversation_id = ? AND account_id = ?",
            (message["conversation_id"], str(account_id)))
        if conversation is not None:
            _schedule_conversation_metadata(db, conversation, account, needs_members=bool(message.get("mentions")))


@active_task
def resolve_private_name(db: Database, conversation_id: str, account_id: int, node_ip: str,
                         *, expected_account: dict | None = None) -> None:
    """从同账号历史或已核实对端的联系人资料补名，迟到结果不覆盖新账号位置。"""
    account = _metadata_account(db, account_id, expected_account)
    if account is None:
        return
    account_ref = str(account_id)
    conversation = db.query_one(
        "SELECT display_name, wecom_conversation_id FROM conversations "
        "WHERE account_id = ? AND conversation_id = ? AND conversation_type = 'private'",
        (account_ref, conversation_id))
    if not conversation or not _private_name_missing(conversation, account):
        return
    wecom_id = conversation["wecom_conversation_id"]
    self_id, self_name = account["user_id"], account["username"] or ""
    peer_ids = private_peer_ids(wecom_id, self_id)
    peer_id = next(iter(peer_ids)) if len(peer_ids) == 1 else ""
    name = ""
    for sender in db.query_all(
            "SELECT sender_id, sender_name FROM messages WHERE account_id = ? AND conversation_id = ? "
            "AND direction = 'in' ORDER BY id DESC", (account_ref, conversation_id)):
        name = private_sender_name(sender["sender_id"], sender["sender_name"], peer_ids, self_id, self_name, wecom_id)
        if name:
            break
    if not name and peer_id:
        peer = lookup_user(account["node_ip"], account["client_id"], peer_id, http_port=account["http_port"])
        if peer and peer["user_id"] == peer_id:
            name = valid_peer_name(peer["name"], peer_id, self_id, self_name, wecom_id)
    if name:
        with db.transaction() as connection:
            if not _metadata_account_current(connection, account):
                return
            connection.execute(
                "UPDATE conversations SET display_name = ?, updated_at = ? "
                "WHERE account_id = ? AND conversation_id = ? AND conversation_type = 'private' "
                "AND wecom_conversation_id = ? AND display_name IS ?",
                (name, now_ts(), account_ref, conversation_id, wecom_id, conversation["display_name"]))


@active_task
def cache_group_members(db: Database, message: dict[str, Any], node_ip: str,
                        *, expected_account: dict | None = None) -> None:
    """后台补齐缺失成员，单次提交整批缓存，避免覆盖查询期间产生的新缓存。"""
    conversation_id = message["conversation_id"]
    if db.query_one("SELECT 1 FROM group_members WHERE conversation_id = ? LIMIT 1", (conversation_id,)):
        return
    account = _metadata_account(db, int(message["account_id"]), expected_account)
    if account is None:
        return
    conversation = db.query_one(
        "SELECT wecom_conversation_id FROM conversations WHERE conversation_id = ? "
        "AND account_id = ? AND conversation_type = 'group'", (conversation_id, str(account["id"])))
    if conversation is None:
        return
    actual = conversation["wecom_conversation_id"]
    try:
        members = group_members(account["node_ip"], account["client_id"], actual, http_port=account["http_port"])
    except WelingError as exc:
        logger.warning("获取群成员失败 conversation=%s: %s", conversation_id, exc)
        return
    if not members:
        return
    names = {member["userId"]: member["name"] for member in members}
    with db.transaction() as connection:
        if not _metadata_account_current(connection, account):
            return
        current = connection.execute(
            "SELECT 1 FROM conversations WHERE conversation_id = ? AND account_id = ? "
            "AND conversation_type = 'group' AND wecom_conversation_id = ?",
            (conversation_id, str(account["id"]), actual)).fetchone()
        if current is None:
            return
        old = {row["user_id"]: row["name"] for row in connection.execute(
            "SELECT user_id, name FROM group_members WHERE conversation_id = ?", (conversation_id,))}
        if old:
            return
        now = now_ts()
        connection.execute("DELETE FROM group_members WHERE conversation_id = ?", (conversation_id,))
        connection.executemany(
            "INSERT INTO group_members (conversation_id, user_id, name, updated_at) VALUES (?, ?, ?, ?)",
            [(conversation_id, user_id, name, now) for user_id, name in names.items()])
        if old != names:
            connection.execute(
                "UPDATE conversations SET message_version = COALESCE(message_version, 0) + 1, updated_at = ? "
                "WHERE conversation_id = ?", (now, conversation_id))


@active_task
def resolve_group_name(db: Database, message: dict[str, Any], account_id: int, node_ip: str,
                       *, expected_account: dict | None = None) -> None:
    """后台查询该账号全部群名；读取及提交均使用同一已核实账号位置。"""
    conversation_id = message["conversation_id"]
    account = _metadata_account(db, account_id, expected_account)
    if account is None:
        return
    if message.get("room_name"):
        with db.transaction() as connection:
            if _metadata_account_current(connection, account):
                connection.execute("UPDATE conversations SET display_name = ?, updated_at = ? "
                                   "WHERE account_id = ? AND conversation_id = ? AND conversation_type = 'group'",
                                   (message["room_name"], now_ts(), str(account_id), conversation_id))
        return
    row = db.query_one("SELECT display_name, wecom_conversation_id FROM conversations "
                       "WHERE account_id = ? AND conversation_id = ? AND conversation_type = 'group'",
                       (str(account_id), conversation_id))
    if not row or group_name_known(db, conversation_id, row["wecom_conversation_id"], row["display_name"]):
        return
    # 异步查询期间可能收到带新群名的回调，写回时只更新仍与查询前一致的会话。
    snapshot = [dict(item) for item in db.query_all(
        "SELECT conversation_id, wecom_conversation_id, display_name FROM conversations "
        "WHERE account_id = ? AND conversation_type = 'group'", (str(account_id),))]
    try:
        names = group_names(account["node_ip"], account["client_id"], account["http_port"])
    except WelingError as exc:
        logger.info("查询群名失败 account=%s: %s", account_id, exc)
        return
    remember_group_names(db, names, account_id, expected_account=account, snapshot=snapshot)


def group_name_known(db: Database, conversation_id: str, wecom_conversation_id: str, display_name: str) -> bool:
    """一个群会话是否已经有了群名。

    显示名为空，或者还是企微的真实群 ID（新建会话时用它顶替），说明还没有群名；
    显示名是群里某个成员的 ID 时也一样。「还是原始 ID」要和真实群 ID 比，不能和内部标识比。
    """
    if not display_name or display_name == wecom_conversation_id:
        return False
    return not db.query_one(
        "SELECT 1 FROM messages WHERE conversation_id = ? AND sender_id = ? LIMIT 1",
        (conversation_id, display_name),
    )


@active_task
def remember_group_names(db: Database, names: dict[str, str], account_id: int,
                         *, expected_account: dict | None = None, snapshot: list[dict]) -> None:
    """群名批量提交；保护查询期间收到的新名称和账号位置变化。"""
    if not names:
        return
    account = _metadata_account(db, account_id, expected_account)
    if account is None:
        return
    with db.transaction() as connection:
        if not _metadata_account_current(connection, account):
            return
        now = now_ts()
        connection.executemany(
            "UPDATE conversations SET display_name = ?, updated_at = ? "
            "WHERE account_id = ? AND conversation_id = ? AND wecom_conversation_id = ? "
            "AND conversation_type = 'group' AND display_name IS ?",
            [(names[item["wecom_conversation_id"]], now, str(account_id), item["conversation_id"],
              item["wecom_conversation_id"], item["display_name"]) for item in snapshot
             if names.get(item["wecom_conversation_id"]) and names[item["wecom_conversation_id"]] != item["display_name"]])


def _scan_conversation_metadata(db: Database, cursor: str) -> str:
    """每轮仅按会话主键向后读一页，消息查询只限缺失资料的具体会话。"""
    rows = db.query_all(
        "SELECT c.conversation_id, c.account_id, c.conversation_type, c.wecom_conversation_id, c.display_name "
        "FROM conversations c WHERE c.conversation_id > ? ORDER BY c.conversation_id LIMIT ?",
        (cursor, METADATA_SCAN_PAGE))
    accounts = {}
    for conversation in rows:
        account_ref = conversation["account_id"]
        if not str(account_ref).isdigit():
            continue
        account_id = int(account_ref)
        if account_id not in accounts:
            accounts[account_id] = _metadata_account(db, account_id)
        account = accounts[account_id]
        if account is not None:
            _schedule_conversation_metadata(db, conversation, account)
    return rows[-1]["conversation_id"] if len(rows) == METADATA_SCAN_PAGE else ""


def backfill_group_names(db: Database) -> None:
    """低频恢复缺失会话资料：队列满、空结果和重启后均不依赖新消息触发。"""
    key = str(db.path)
    with _metadata_lock:
        if key in _metadata_monitors:
            return
        _metadata_monitors.add(key)
    cursor = ""
    pause = threading.Event()
    try:
        while True:
            try:
                with active_work() as admitted:
                    if admitted:
                        cursor = _scan_conversation_metadata(db, cursor)
                with _metadata_lock:
                    expired = [item for item, deadline in _metadata_retry_after.items() if deadline <= time.monotonic()]
                    for item in expired:
                        _metadata_retry_after.pop(item, None)
            except Exception as exc:
                logger.warning("会话资料恢复扫描失败: %s", exc)
            pause.wait(METADATA_SCAN_SECONDS)
    finally:
        with _metadata_lock:
            _metadata_monitors.discard(key)


def store_new_friend_notice(db: Database, notice: dict[str, Any], account_id: int) -> bool:
    """幂等保存系统提示，复用调用方事务；不登记普通消息功能或推导客户身份。"""
    actual = str(notice["conversation_id"])
    account_ref = str(account_id)
    now = now_ts()
    with db.transaction() as connection:
        if connection.execute(
                "SELECT 1 FROM messages WHERE account_id = ? AND message_id = ?",
                (account_ref, notice["message_id"])).fetchone():
            return False
        conversation = ensure_conversation(
            connection, account_ref, actual, client_id=notice["client_id"], conversation_type="private")
        conversation_id = conversation["conversation_id"]
        cursor = connection.execute(
            "INSERT INTO messages (message_id, conversation_id, account_id, client_id, conversation_type, "
            "sender_id, sender_name, receiver_id, content, content_type, message_type, event_type, direction, "
            "send_time, received_at, raw_json, created_at) "
            "VALUES (?, ?, ?, ?, 'private', ?, '', ?, ?, ?, 'new_friend_notice', 11041, 'system', ?, ?, ?, ?)",
            (notice["message_id"], conversation_id, account_ref, notice["client_id"], notice["sender_id"],
             notice["receiver_id"], notice["content"], notice["content_type"], notice["send_time"] or now,
             now, notice["raw_json"], now))
        connection.execute(
            "UPDATE conversations SET last_message = ?, last_message_at = ?, updated_at = ?, "
            "message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ?",
            (notice["content"][:200], now, now, conversation_id))
    notice["account_id"] = account_id
    notice["wecom_conversation_id"] = actual
    notice["conversation_id"] = conversation_id
    notice["message_row_id"] = cursor.lastrowid
    return True


def store_message(db: Database, message: dict[str, Any], account_id: int, node_ip: str) -> bool:
    """写入会话和消息。返回 False 表示这条消息之前已经存过。

    传进来时 message["conversation_id"] 必须是企微的真实会话 ID（回调里取出来的就是它，R: 群、S: 私聊）。
    会话按「账号 + 真实会话 ID」查找或新建。写完后 message["conversation_id"] 改写成这个账号下
    该会话的内部标识，message["wecom_conversation_id"] 是真实 ID，message["message_row_id"]
    是这条消息在 messages 表里的行号，后面的自动流程都用它们。
    """
    wecom_conversation_id = str(message["conversation_id"])
    if wecom_conversation_id.startswith("conv_"):
        # 把内部的会话标识当成真实会话传了进来：照常处理会建出一个真实 ID 不存在的会话，所以直接报错
        raise ValueError("store_message 需要企微的真实会话 ID，不能传内部的会话标识")
    message["account_id"] = account_id
    now = now_ts()
    account_ref = str(account_id)
    conversation_type = message["conversation_type"]

    # 私聊只使用真实会话 ID 中由账号稳定 ID 证实的对端，名称只取该对端的入站消息。
    # 群聊是群名：回调报文里有就用，没有的话向微灵查询（见 resolve_group_name）。
    is_group = conversation_type == "group"
    peer_id = None
    display_name = None
    if is_group:
        display_name = message.get("room_name") or None
    else:
        account = db.query_one("SELECT user_id, username FROM accounts WHERE id = ?", (account_id,))
        if account:
            peer_ids = private_peer_ids(wecom_conversation_id, account["user_id"])
            peer_id = next(iter(peer_ids)) if len(peer_ids) == 1 else None
            if message["direction"] == "in":
                display_name = private_sender_name(message["sender_id"], message["sender_name"], peer_ids,
                                                   account["user_id"], account["username"], wecom_conversation_id)

    # 工作台发出消息时已经写过一条记录，微灵随后还会把这条消息回调一次。
    # 同一个账号、同一个会话、内容相同、时间相近的外发消息视为同一条，不再重复保存。
    # 先于写入判断：重复的那次回调不建会话，也不改会话的任何状态
    if message["direction"] == "out" and message.get("message_id") and not str(message["message_id"]).startswith("out-"):
        sent_at = message["send_time"] or now
        echo = db.query_one(
            "SELECT m.id, c.conversation_id FROM messages m JOIN conversations c ON c.conversation_id = m.conversation_id "
            "WHERE c.account_id = ? AND c.wecom_conversation_id = ? AND m.direction = 'out' AND m.content = ? "
            "AND m.message_type = ? AND ABS(m.send_time - ?) <= 60 LIMIT 1",
            (account_ref, wecom_conversation_id, message["content"], message["message_type"], sent_at),
        )
        if echo:
            message.update(conversation_id=echo["conversation_id"], wecom_conversation_id=wecom_conversation_id,
                           message_row_id=echo["id"], outbound_echo=True)
            return False
        # 带 @ 的消息：工作台保存的正文前面多了「@成员名称」，发出去的原始正文记在 raw_json 里
        echo = db.query_one(
            "SELECT m.id, c.conversation_id FROM messages m JOIN conversations c ON c.conversation_id = m.conversation_id "
            "WHERE c.account_id = ? AND c.wecom_conversation_id = ? AND m.direction = 'out' AND m.message_type = ? "
            "AND ABS(m.send_time - ?) <= 60 AND json_extract(m.raw_json, '$.sent_content') = ? LIMIT 1",
            (account_ref, wecom_conversation_id, message["message_type"], sent_at, message["content"]),
        )
        if echo:
            message.update(conversation_id=echo["conversation_id"], wecom_conversation_id=wecom_conversation_id,
                           message_row_id=echo["id"], outbound_echo=True)
            return False

    # 会话和消息在同一件事务里确定：找到或建出这个账号下的会话，再写入消息
    is_image = bool(message.get("image"))
    is_audio = bool(message.get("audio"))
    is_video = bool(message.get("video"))
    last_message = message["content"][:200] or f"[{message['message_type'] or '消息'}]"
    # 消息、会话的摘要和版本号一起写入：工作台不会读到「版本号变了、消息还没存进去」的中间状态。
    # 重复的消息写不进去，版本号也不会变
    try:
        with db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            conversation = ensure_conversation(
                connection, account_ref, wecom_conversation_id, client_id=message["client_id"],
                conversation_type=conversation_type,
                display_name=display_name or peer_id or wecom_conversation_id)
            conversation_id = conversation["conversation_id"]
            cursor = connection.execute(
                "INSERT INTO messages (message_id, conversation_id, account_id, client_id, conversation_type, "
                "sender_id, sender_name, receiver_id, content, content_type, message_type, event_type, direction, "
                "send_time, received_at, raw_json, image_file, audio_file, video_file, mentions, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (message["message_id"], conversation_id, account_ref, message["client_id"], conversation_type,
                 message["sender_id"], message["sender_name"], message["receiver_id"], message["content"],
                 message["content_type"], message["message_type"], message["event_type"], message["direction"],
                 message["send_time"] or now, now, message["raw_json"], None, None, None,
                 json.dumps(message["mentions"], ensure_ascii=False) if message.get("mentions") else None, now),
            )
            connection.execute(
                "UPDATE conversations SET last_message = ?, last_message_at = ?, updated_at = ?, "
                "message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ?",
                (last_message, now, now, conversation_id),
            )
            # 回调已携带群名时直接随消息保存；缺失资料再交给后台，不等待网络查询。
            if is_group and display_name:
                connection.execute("UPDATE conversations SET display_name = ? WHERE conversation_id = ?",
                                   (display_name, conversation_id))
            from .message_dispatch import enqueue
            pending_message = {**message, "conversation_id": conversation_id,
                               "wecom_conversation_id": wecom_conversation_id,
                               "message_row_id": cursor.lastrowid}
            enqueue(connection, pending_message)
    except Exception as exc:
        # 同一个账号下 message_id 有唯一约束，重复插入说明之前已经存过。事务已经回滚，
        # 新建的会话也一起撤销，会话的版本号没有变
        if "UNIQUE" in str(exc):
            return False
        raise
    message["conversation_id"] = conversation_id
    message["wecom_conversation_id"] = wecom_conversation_id
    message["message_row_id"] = cursor.lastrowid

    try:
        queue_conversation_metadata(db, message, account_id)
    except Exception as exc:
        # 元信息可从已提交会话恢复，不让可选补查影响本条回调的成功响应。
        logger.warning("登记会话资料补查失败 conversation=%s，将由轮询恢复: %s", conversation_id, exc)
    if is_image:
        import threading
        threading.Thread(target=download_image_with_retry,
                         args=(db, message["message_row_id"], node_ip), daemon=True).start()
    elif is_audio or is_video:
        import threading
        media_kind = "voice" if is_audio else "video"
        threading.Thread(target=download_media_with_retry,
                         args=(db, message["message_row_id"], node_ip, media_kind), daemon=True).start()
    return True


def account_endpoint(db: Database, account_id: int | str, fallback_ip: str = "") -> tuple[str, int, int | None]:
    """一个账号此刻的接入地址：(微灵所在电脑的 IP, Client ID, HTTP 端口)。

    每次要用的时候现查：账号换过电脑或端口后（见 ensure_account 的合并），后台还在重试的
    任务必须按新的地址去找微灵，不能沿用第一次拿到的地址。查不到账号时用调用方给的地址。
    """
    row = db.query_one("SELECT node_ip, client_id, http_port FROM accounts WHERE id = ?", (int(account_id),))
    if not row:
        return fallback_ip, 0, None
    return row["node_ip"] or fallback_ip, int(row["client_id"]), row["http_port"]


@active_task
def fetch_image(db: Database, message: dict[str, Any], node_ip: str) -> str | None:
    """下载客户发来的图片并保存到 data/media。成功返回文件名，失败返回 None。

    文件名前面带上这条消息的行号：两个账号收到同一张图（message_id 相同）时各存一份，
    也不会覆盖迁移进来的旧图片（它们按「消息ID.扩展名」命名，没有行号前缀）。

    node_ip 只是账号记录查不到时的备用地址；正常按账号此刻登记的地址下载。
    """
    host, client_id, http_port = account_endpoint(db, message["account_id"], node_ip)
    try:
        body = download_image(host, client_id, message["image"], http_port=http_port)
        extension, _ = sniff_image_type(body)
    except WelingError as exc:
        logger.info("图片暂时无法下载 message=%s: %s", message["message_id"], exc)
        return None
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    image_file = f"{message['message_row_id']}-{message['message_id']}{extension}"
    (MEDIA_DIR / image_file).write_bytes(body)
    return image_file


@active_task
def fetch_media(db: Database, message: dict[str, Any], node_ip: str, media_kind: str) -> str | None:
    """下载语音或视频并保存到 data/media。"""
    host, client_id, http_port = account_endpoint(db, message["account_id"], node_ip)
    try:
        body, extension, _ = download_remote_media(
            host, client_id, message[media_kind], media_kind, http_port=http_port)
    except (WelingError, ValueError, OSError) as exc:
        logger.info("%s 下载失败 message=%s: %s", media_kind, message["message_id"], exc)
        return None
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{message['message_row_id']}-{message['message_id']}{extension}"
    (MEDIA_DIR / filename).write_bytes(body)
    return filename


def download_media_with_retry(db: Database, message_row_id: int, node_ip: str, media_kind: str) -> None:
    """后台重试下载语音或视频，成功后更新消息版本。"""
    column = "audio_file" if media_kind == "voice" else "video_file"
    for attempt, delay in enumerate((0, *IMAGE_RETRY_DELAYS)):
        if delay:
            time.sleep(delay)
        while True:
            outcome = download_media_attempt(db, message_row_id, node_ip, media_kind, column, attempt)
            if outcome != "retry":
                break
            time.sleep(1)
        if outcome == "done":
            return
    logger.warning("%s 下载失败，已放弃 row=%s", media_kind, message_row_id)


@active_task
def download_media_attempt(db: Database, message_row_id: int, node_ip: str, media_kind: str,
                           column: str, attempt: int) -> str:
    row = db.query_one(
        f"SELECT account_id, message_id, raw_json FROM messages WHERE id = ? AND {column} IS NULL",
        (message_row_id,),
    )
    if not row:
        return "done"
    try:
        event = json.loads(row["raw_json"])
    except (TypeError, ValueError):
        return "retry"
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    payload = media_payload(data, media_kind)
    if not payload:
        return "retry"
    message = {
        "message_id": row["message_id"],
        "message_row_id": message_row_id,
        "account_id": row["account_id"],
        media_kind: payload,
    }
    filename = fetch_media(db, message, node_ip, media_kind)
    if not filename:
        return "retry"
    with db.connection() as connection:
        cursor = connection.execute(
            f"UPDATE messages SET {column} = ? WHERE id = ? AND {column} IS NULL",
            (filename, message_row_id),
        )
        if cursor.rowcount:
            connection.execute(
                "UPDATE conversations SET updated_at = ?, message_version = COALESCE(message_version, 0) + 1 "
                "WHERE conversation_id = (SELECT conversation_id FROM messages WHERE id = ?)",
                (now_ts(), message_row_id),
            )
    logger.info("%s 下载成功 message=%s 第 %d 次尝试", media_kind, row["message_id"], attempt + 1)
    return "done"


# 图片刚收到时，微灵往往还没准备好这张图。按这个间隔重试（秒），全部失败后放弃
IMAGE_RETRY_DELAYS = (3, 6, 12, 25, 50, 100, 200, 400)


def download_image_with_retry(db: Database, message_row_id: int, node_ip: str) -> None:
    """在后台反复尝试下载一张图片，成功后把文件名写到这条消息上。

    按消息的行号定位：两个账号收到同一条消息时 message_id 相同，行号不会。
    """
    for attempt, delay in enumerate((0, *IMAGE_RETRY_DELAYS)):
        if delay:
            time.sleep(delay)
        while True:
            outcome = download_image_attempt(db, message_row_id, node_ip, attempt)
            if outcome is not None:
                break
            # 待机期间保留重试线程，所有等待均在活动锁外。
            time.sleep(1)
        if outcome == "done":
            return
    logger.warning("图片下载失败，已放弃 row=%s", message_row_id)


@active_task
def download_image_attempt(db: Database, message_row_id: int, node_ip: str, attempt: int) -> str:
    """一次下载及消息版本更新，重试等待交给锁外的驱动线程。"""
    # 每次重新读取，报文和账号信息可能在这期间补全。
    row = db.query_one(
        "SELECT account_id, message_id, raw_json FROM messages WHERE id = ? AND image_file IS NULL",
        (message_row_id,),
    )
    if not row:
        return "done"
    event = json.loads(row["raw_json"])
    message = {"message_id": row["message_id"], "message_row_id": message_row_id, "account_id": row["account_id"],
               "image": {"file_id": (event.get("data") or {}).get("cdn", {}).get("file_id")
                         or (((event.get("data") or {}).get("image_list") or [{}])[0].get("cdn") or {}).get("file_id")}}
    image_file = fetch_image(db, message, node_ip)
    if not image_file:
        return "retry"
    with db.connection() as connection:
        cursor = connection.execute(
            "UPDATE messages SET image_file = ? WHERE id = ? AND image_file IS NULL",
            (image_file, message_row_id))
        if cursor.rowcount:
            connection.execute(
                "UPDATE conversations SET updated_at = ?, message_version = COALESCE(message_version, 0) + 1 "
                "WHERE conversation_id = (SELECT conversation_id FROM messages WHERE id = ?)",
                (now_ts(), message_row_id))
    logger.info("图片下载成功 message=%s 第 %d 次尝试", row["message_id"], attempt + 1)
    return "done"
