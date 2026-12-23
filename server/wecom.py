"""微灵回调接收、账号查询，以及向微灵发送消息和下载图片。

回调请求体与旧系统一致：顶层 type、client、data。
来源 IP 识别接入电脑，client 识别该电脑上的企微账号。
"""
from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .conversation_identity import (
    ensure_conversation, find_conversation, peer_of as private_peer_of, private_peer_ids, private_sender_name,
    valid_peer_name, wecom_id_of_message,
)
from .db import Database, now_ts
from .runtime_paths import MEDIA_DIR, active_task, active_work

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
# 客户发来图片时的事件类型
EVENT_IMAGE = 11042
IMAGE_CONTENT_TYPES = {14, 101, 123}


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


def is_system_event(event: dict[str, Any]) -> bool:
    """判断一条回调是不是系统消息：已读上报、会话状态提醒、联系人验证通过通知等。

    系统消息只用来登记账号，不进入聊天记录，也不触发 AI 建议。
    """
    data = event.get("data")
    if not isinstance(data, dict):
        return True
    event_type = event.get("type", event.get("event_type"))
    content = str(data.get("content") or data.get("text_content") or "").strip()
    if event_type == EVENT_READ_RECEIPT:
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

    # 图片：微灵发来时是 11042 事件，data 里有下载图片用的 cdn 描述
    content_type = data.get("content_type")
    is_image = event_type == EVENT_IMAGE or content_type in IMAGE_CONTENT_TYPES
    if is_image and not message_type:
        message_type = "image"

    return {
        "message_id": str(message_id) if message_id else None,
        "conversation_id": str(conversation_id),
        "client_id": int(event.get("client") or 1),
        "sender_id": str(sender),
        "sender_name": str(data.get("sender_name") or data.get("sender_nick") or ""),
        "receiver_id": str(data.get("receiver") or ""),
        "content": content if isinstance(content, str) else "",
        "content_type": content_type if isinstance(content_type, int) else None,
        "message_type": str(message_type or ""),
        "image": {"cdn_type": data.get("cdn_type"), "cdn": first_cdn(data)} if is_image else None,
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


def first_cdn(data: dict[str, Any]) -> dict | None:
    """图片消息的下载信息可能在 data.cdn，也可能在 data.image_list[0].cdn。"""
    if isinstance(data.get("cdn"), dict):
        return data["cdn"]
    images = data.get("image_list")
    if isinstance(images, list):
        for image in images:
            if isinstance(image, dict) and isinstance(image.get("cdn"), dict):
                return image["cdn"]
    return None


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
_callback_account_checks_lock = threading.Lock()
_account_connection_locks: dict[tuple, threading.RLock] = {}


def account_connection_lock(db: Database, ip: str, client_id: int):
    with _callback_account_checks_lock:
        return _account_connection_locks.setdefault((str(db.path), ip, client_id), threading.RLock())


def check_login_status(db: Database) -> dict[str, int]:
    """主动检测每个账号的登录状态，返回 {已登录: 数量, 未登录: 数量}。

    收到回调会把账号标成已登录，但微灵断开、企微退出后不会有任何通知，
    所以定时向每台电脑上的微灵查询一次。明确查不到账号、或查到的不是登记的企微 ID
    （这个 Client 换成别的企微账号登录了），才算未登录。超时或接口错误保留原状态。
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
    """每轮重新验证账号与命令端口，查询失败不改变已有登录状态。"""
    try:
        account = db.query_one("SELECT * FROM accounts WHERE id = ?", (int(account["id"]),))
        if account is None or int(account["client_id"]) <= 0:
            return None
        expected = (account["user_id"] or "").strip()
        info, command_port = probe_account_connection(
            int(account["client_id"]), account["node_ip"], account["http_port"], expected)
        if info and not expected:
            save_account_info(db, int(account["id"]), info, account["node_ip"], account["client_id"], command_port)
            return 1
        logged_in = 1 if info and info["user_id"] == expected else 0
        values = {"logged_in": logged_in}
        if logged_in:
            values["http_port"] = command_port
            values.update({
                key: info[key] for key in ("username", "corp_name")
                if not (account[key] or "").strip() and info[key]
            })
        if any(account[key] != value for key, value in values.items()):
            assignments = []
            for key in values:
                if key in {"username", "corp_name"}:
                    assignments.append(f"{key} = CASE WHEN TRIM(COALESCE({key}, '')) = '' THEN ? ELSE {key} END")
                else:
                    assignments.append(f"{key} = ?")
            with db.transaction() as connection:
                changed = connection.execute(
                    f"UPDATE accounts SET {', '.join(assignments)}, updated_at = ? "
                    "WHERE id = ? AND node_ip = ? AND client_id = ? AND user_id IS ? AND http_port IS ? "
                    "AND logged_in = ? AND updated_at = ?",
                    (*values.values(), now_ts(), int(account["id"]), account["node_ip"],
                     account["client_id"], account["user_id"], account["http_port"],
                     account["logged_in"], account["updated_at"])).rowcount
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
    }


class WelingError(Exception):
    """微灵返回了失败结果，或者无法连接。"""


def exec_command(node_ip: str, client_id: int, command: int, data: dict, *, http_port: int | None = None,
                 timeout: float = 10.0, raw: bool = False, get_data: bool = False):
    """调用某个节点上微灵的命令。

    get_data 为 True 时要求微灵返回查询结果（不带这个参数时微灵只回复“指令已发送”）；
    raw 为 True 时返回原始字节，用于下载图片。
    """
    if int(command) in (11029, 11030, SEND_AT_COMMAND):
        result = exec_send_command(node_ip, client_id, command, data, http_port=http_port,
                                   timeout=timeout, raw=raw, get_data=get_data)
        if result is None:
            raise WelingError("当前后端未生效，未执行微灵发送命令")
        return result
    return _exec_command(node_ip, client_id, command, data, http_port=http_port,
                         timeout=timeout, raw=raw, get_data=get_data)


@active_task
def exec_send_command(node_ip: str, client_id: int, command: int, data: dict, *, http_port: int | None = None,
                      timeout: float = 10.0, raw: bool = False, get_data: bool = False):
    """活动检查与真正的 HTTP 发送共用处理权，localhost 发送也不能绕过。"""
    return _exec_command(node_ip, client_id, command, data, http_port=http_port,
                         timeout=timeout, raw=raw, get_data=get_data)


def _exec_command(node_ip: str, client_id: int, command: int, data: dict, *, http_port: int | None = None,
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


def ensure_node(db: Database, ip: str) -> None:
    now = now_ts()
    db.execute(
        "INSERT INTO nodes (ip, name, created_at, last_seen_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(ip) DO UPDATE SET last_seen_at = excluded.last_seen_at",
        (ip, f"电脑 {ip}", now, now),
    )


def ensure_account(db: Database, ip: str, client_id: int, http_port: int | None = None,
                   *, reported_user_id: str = "") -> int:
    """同一接入位置只进行一次验证，避免同时到达的回调重复查询。"""
    with account_connection_lock(db, ip, client_id):
        return _ensure_account(db, ip, client_id, http_port, reported_user_id)


def _ensure_account(db: Database, ip: str, client_id: int, http_port: int | None,
                    reported_user_id: str) -> int:
    """验证回调接入位置，再按稳定账号 ID 同步当前 IP、Client 和命令端口。"""
    now = now_ts()
    db.execute(
        "INSERT OR IGNORE INTO accounts (node_ip, client_id, http_port, logged_in, created_at, updated_at) "
        "VALUES (?, ?, ?, 0, ?, ?)",
        (ip, client_id, http_port, now, now),
    )
    row = db.query_one(
        "SELECT id, user_id, logged_in, http_port FROM accounts WHERE node_ip = ? AND client_id = ?", (ip, client_id))
    account_id = int(row["id"])
    # 普通消息最多每 30 秒重查一次；新地址、未登录或尚未确认身份时立即检查。
    key = (str(db.path), ip, client_id, row["user_id"], row["http_port"])
    checked_at = time.monotonic()
    if row["user_id"] and row["logged_in"] and (not reported_user_id or reported_user_id == row["user_id"]):
        with _callback_account_checks_lock:
            previous = _callback_account_checks.get(key)
            if previous is not None and checked_at - previous < LOGIN_CHECK_SECONDS:
                return account_id
    try:
        expected = reported_user_id or row["user_id"] or ""
        info, command_port = probe_account_connection(client_id, ip, row["http_port"], expected)
    except WelingError as exc:
        logger.warning("回调账号连接验证失败，保留原配置 node=%s client=%s account=%s: %s",
                       ip, client_id, account_id, exc)
        if reported_user_id and row["user_id"] and reported_user_id != row["user_id"]:
            raise
        return account_id
    if info is None:
        if reported_user_id and row["user_id"] and reported_user_id != row["user_id"]:
            raise WelingError("新登录账号尚未通过微灵验证，暂不归入旧账号")
        return account_id
    if reported_user_id and info["user_id"] != reported_user_id:
        raise WelingError("回调账号与微灵当前 Client 的身份不符，等待重新确认")
    if row["user_id"] and info["user_id"] != row["user_id"] and not reported_user_id:
        raise WelingError("Client 身份已变化，需要回调账号信息验证后重新绑定")
    verified_id = save_account_info(db, account_id, info, ip, client_id, command_port)
    with _callback_account_checks_lock:
        _callback_account_checks[(str(db.path), ip, client_id, info["user_id"], command_port)] = checked_at
    return verified_id


def save_account_info(db: Database, account_id: int, info: dict[str, str], ip: str,
                      client_id: int, http_port: int | None = None) -> int:
    """保存已验证的身份及连接；同账号换位置时保留原有历史和设置。"""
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
        existing = connection.execute(
            "SELECT id FROM accounts WHERE user_id = ? AND id != ?", (info["user_id"], account_id)).fetchone()
        if source["user_id"] and source["user_id"] != info["user_id"]:
            # Client 被另一个账号接管时，旧账号只解除连接，不移动它的聊天和分组。
            # 非正 Client 表示历史账号已无活动绑定，后台不会再向这个 Client 发查询。
            connection.execute("UPDATE accounts SET client_id = -id, logged_in = 0, updated_at = ? WHERE id = ?",
                               (now, account_id))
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
        current = connection.execute(
            "SELECT username, corp_name FROM accounts WHERE id = ?", (keep_id,)
        ).fetchone()
        username = info["username"] or (current["username"] if current else "")
        corp_name = info["corp_name"] or (current["corp_name"] if current else "")
        # IP、Client、端口来自本次成功的身份探测，在同一事务中一起替换旧连接。
        connection.execute(
            "UPDATE accounts SET user_id = ?, username = ?, corp_name = ?, node_ip = ?, client_id = ?, "
            "http_port = ?, logged_in = 1, updated_at = ? WHERE id = ?",
            (info["user_id"], username, corp_name, ip, client_id, http_port or DEFAULT_WELING_PORT, now, keep_id),
        )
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
    # 分组设置里「这个账号对应的人」：只在已有账号最终所属的分组里转移过去。
    # 临时账号原来所在的分组如果已有账号并不属于，那里为临时账号指定的人随之取消（和账号被移出分组一样）
    keep_workspace = connection.execute(
        "SELECT workspace_id FROM workspace_accounts WHERE account_id = ?", (keep_id,)).fetchone()
    for workspace in connection.execute("SELECT id, settings FROM workspaces WHERE settings IS NOT NULL").fetchall():
        settings = json.loads(workspace["settings"] or "{}")
        owners = settings.get("notifyOwners")
        if not isinstance(owners, dict) or str(temporary_id) not in owners:
            continue
        owner = owners.pop(str(temporary_id))
        if keep_workspace and int(keep_workspace["workspace_id"]) == int(workspace["id"]):
            owners.setdefault(str(keep_id), owner)
        settings["notifyOwners"] = owners
        connection.execute("UPDATE workspaces SET settings = ? WHERE id = ?",
                           (json.dumps(settings, ensure_ascii=False), workspace["id"]))
    connection.execute("DELETE FROM accounts WHERE id = ?", (temporary_id,))
    if merged:
        logger.info("合并临时账号 %s 到账号 %s：%s 个会话两边都有记录，消息已并入", temporary_id, keep_id, len(merged))


def peer_of(conversation_id: str, self_id: str) -> str | None:
    return private_peer_of(conversation_id, self_id)


def resolve_private_name(db: Database, conversation_id: str, account_id: int, node_ip: str) -> None:
    """从同账号的对端入站历史或经 ID 校验的联系人资料修复私聊名称。"""
    account = db.query_one("SELECT user_id, username FROM accounts WHERE id = ?", (int(account_id),))
    if not account:
        return
    account_ref = str(account_id)
    conversation = db.query_one(
        "SELECT display_name, wecom_conversation_id FROM conversations "
        "WHERE account_id = ? AND conversation_id = ? AND conversation_type = 'private'",
        (account_ref, conversation_id))
    if not conversation:
        return
    wecom_id = conversation["wecom_conversation_id"]
    self_id = account["user_id"] or ""
    self_name = account["username"] or ""
    peer_ids = private_peer_ids(wecom_id, self_id)
    if not peer_ids:
        return
    peer_id = next(iter(peer_ids)) if len(peer_ids) == 1 else ""
    display_name = (conversation["display_name"] or "").strip()
    if display_name not in peer_ids and valid_peer_name(display_name, peer_id, self_id, self_name, wecom_id):
        return
    name = ""
    for sender in db.query_all(
            "SELECT sender_id, sender_name FROM messages WHERE account_id = ? AND conversation_id = ? "
            "AND direction = 'in' ORDER BY id DESC",
            (account_ref, conversation_id)):
        name = private_sender_name(sender["sender_id"], sender["sender_name"], peer_ids, self_id, self_name, wecom_id)
        if name:
            break
    if not name and peer_id:
        host, client_id, http_port = account_endpoint(db, account_id, node_ip)
        peer = lookup_user(host, client_id, peer_id, http_port=http_port)
        if peer and peer["user_id"] == peer_id:
            name = valid_peer_name(peer["name"], peer_id, self_id, self_name, wecom_id)
    if name:
        # 查询微灵期间其他请求可能已补好名称，只替换本次读到的旧值。
        db.execute(
            "UPDATE conversations SET display_name = ?, updated_at = ? "
            "WHERE account_id = ? AND conversation_id = ? AND conversation_type = 'private' "
            "AND display_name IS ?",
            (name, now_ts(), account_ref, conversation_id, conversation["display_name"]))


def cache_group_members(db: Database, message: dict[str, Any], node_ip: str) -> None:
    """把群成员列表存进 group_members 表。这个账号下的这个群已经有缓存时跳过。

    缓存按内部会话标识存放（每个账号各一份），向微灵查询时用企微的真实群 ID。
    """
    conversation_id = message["conversation_id"]
    if db.query_one("SELECT 1 FROM group_members WHERE conversation_id = ? LIMIT 1", (conversation_id,)):
        return
    try:
        endpoint = account_endpoint(db, int(message["account_id"]), node_ip)
        members = group_members(endpoint[0], endpoint[1], wecom_id_of_message(message), http_port=endpoint[2])
    except WelingError as exc:
        logger.warning("获取群成员失败 conversation=%s: %s", conversation_id, exc)
        return
    now = now_ts()
    for member in members:
        db.execute("INSERT OR REPLACE INTO group_members (conversation_id, user_id, name, updated_at) VALUES (?, ?, ?, ?)",
                   (conversation_id, member["userId"], member["name"], now))


@active_task
def resolve_group_name(db: Database, message: dict[str, Any], account_id: int, node_ip: str) -> None:
    """给群会话补上群名。

    群消息的回调报文里通常没有群名，所以向微灵查询这个账号所在的群列表。
    一次查询能得到全部群名，顺带把这个账号下其他还没有名字的群会话一起补上。
    已经有群名的会话不再查询，避免每条群消息都去问微灵。
    """
    conversation_id = message["conversation_id"]
    if message.get("room_name"):
        db.execute("UPDATE conversations SET display_name = ?, updated_at = ? "
                   "WHERE account_id = ? AND conversation_id = ? AND conversation_type = 'group'",
                   (message["room_name"], now_ts(), str(account_id), conversation_id))
        return
    row = db.query_one("SELECT display_name, wecom_conversation_id FROM conversations "
                       "WHERE account_id = ? AND conversation_id = ? AND conversation_type = 'group'",
                       (str(account_id), conversation_id))
    if not row:
        return
    if group_name_known(db, conversation_id, row["wecom_conversation_id"], row["display_name"]):
        return
    account = db.query_one("SELECT client_id, http_port FROM accounts WHERE id = ?", (int(account_id),))
    if not account:
        return
    try:
        names = group_names(node_ip, int(account["client_id"]), account["http_port"])
    except WelingError as exc:
        logger.info("查询群名失败 account=%s: %s", account_id, exc)
        return
    remember_group_names(db, names, account_id)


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


def remember_group_names(db: Database, names: dict[str, str], account_id: int) -> None:
    """把查到的群名写到这个账号下对应的群会话上。

    查询是按账号进行的，群名只写到这个账号的会话上，不动别的账号下的同一个群。
    """
    now = now_ts()
    for wecom_id, name in names.items():
        db.execute(
            "UPDATE conversations SET display_name = ?, updated_at = ? "
            "WHERE account_id = ? AND wecom_conversation_id = ? AND conversation_type = 'group' AND display_name != ?",
            (name, now, str(account_id), wecom_id, name),
        )


def backfill_group_names(db: Database) -> None:
    """服务启动时，给还没有群名的群会话补查一次群名。每个账号只查一次。"""
    with active_work() as admitted:
        if not admitted:
            return
        accounts = {int(row["id"]): row for row in db.query_all("SELECT id, node_ip FROM accounts")}
        conversations = db.query_all(
            "SELECT conversation_id, account_id FROM conversations WHERE conversation_type = 'group'")
    done: set[int] = set()
    for conversation in conversations:
        account_id = int(conversation["account_id"]) if str(conversation["account_id"]).isdigit() else None
        account = accounts.get(account_id)
        if not account or account_id in done:
            continue
        done.add(account_id)
        resolve_group_name(db, {"conversation_id": conversation["conversation_id"]}, account_id, account["node_ip"])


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
            "SELECT 1 FROM messages m JOIN conversations c ON c.conversation_id = m.conversation_id "
            "WHERE c.account_id = ? AND c.wecom_conversation_id = ? AND m.direction = 'out' AND m.content = ? "
            "AND m.message_type = ? AND ABS(m.send_time - ?) <= 60 LIMIT 1",
            (account_ref, wecom_conversation_id, message["content"], message["message_type"], sent_at),
        )
        if echo:
            return False
        # 带 @ 的消息：工作台保存的正文前面多了「@成员名称」，发出去的原始正文记在 raw_json 里
        echo = db.query_one(
            "SELECT 1 FROM messages m JOIN conversations c ON c.conversation_id = m.conversation_id "
            "WHERE c.account_id = ? AND c.wecom_conversation_id = ? AND m.direction = 'out' AND m.message_type = ? "
            "AND ABS(m.send_time - ?) <= 60 AND json_extract(m.raw_json, '$.sent_content') = ? LIMIT 1",
            (account_ref, wecom_conversation_id, message["message_type"], sent_at, message["content"]),
        )
        if echo:
            return False

    # 会话和消息在同一件事务里确定：找到或建出这个账号下的会话，再写入消息
    is_image = bool(message.get("image"))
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
                "send_time, received_at, raw_json, image_file, mentions, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (message["message_id"], conversation_id, account_ref, message["client_id"], conversation_type,
                 message["sender_id"], message["sender_name"], message["receiver_id"], message["content"],
                 message["content_type"], message["message_type"], message["event_type"], message["direction"],
                 message["send_time"] or now, now, message["raw_json"], None,
                 json.dumps(message["mentions"], ensure_ascii=False) if message.get("mentions") else None, now),
            )
            connection.execute(
                "UPDATE conversations SET last_message = ?, last_message_at = ?, updated_at = ?, "
                "message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ?",
                (last_message, now, now, conversation_id),
            )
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

    if is_group:
        resolve_group_name(db, message, account_id, node_ip)
    else:
        resolve_private_name(db, conversation_id, account_id, node_ip)
    # 群消息里带了 @ 时，缓存一份群成员，聊天记录里才能把成员 ID 显示成名称
    if message.get("mentions") and conversation_type == "group":
        cache_group_members(db, message, node_ip)
    if is_image:
        import threading
        threading.Thread(target=download_image_with_retry,
                         args=(db, message["message_row_id"], node_ip), daemon=True).start()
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
