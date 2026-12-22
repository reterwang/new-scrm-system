"""读表发消息：定时读飞书多维表，把到点的记录用企微发出去。

分组设置里有两个这样的功能，读取的表不同：
- 自由市场挑货记录表：没有发送人一列，由这个分组里在目标群里的账号发送，所以分组里有多个账号也没关系；
- 客服发消息表：有「发送方ID」一列，表里填谁的企微 ID，就由哪个账号发送。

每轮的处理方式和旧系统一致：
- 每隔一段时间读一次表，只读日期是今天的记录；
- 记录最后修改不满 20 秒时不发送，等文字和图片都填完；
- 到点后先发文字（可以 @ 人），再按顺序发图片；全部发完后把表里的「是否已发送」改成已发送；
- 每条记录在本系统里有一行进度：文字发到哪、图片发到哪。中途失败后重试时接着发，不会重复发出已经发出的部分；
- 客服发消息表有「错误信息」一列，发送失败时把原因写进去，清空后可以重新发送。

表里的日期和时间按北京时间判断。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any

from .conversation_identity import ensure_conversation
from .db import Database, now_ts
from .feishu import FeishuBot, FeishuError
from . import wecom
from .settings import clean_settings
from .wecom import WelingError
from .whitelist import parse_table_url, cell_text
from .runtime_paths import MEDIA_DIR, active_task, backend_is_active

logger = logging.getLogger("qimu.table_send")

# 从飞书下载的图片放在 data/media，和其他图片一样通过 /media 在工作台里显示
IMAGE_DIR = MEDIA_DIR
# 多久读一次表（秒）
POLL_SECONDS = 20
# 记录最后修改后至少等这么久才发送，等文字和图片都填完
SETTLE_SECONDS = 20
# 发送失败后隔多久再试（秒）
RETRY_SECONDS = 60
# 同一条记录最多尝试的次数，超过后停下，等人在表里处理
MAX_ATTEMPTS = 4
# 单个附件最大 25 MB
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
BEIJING = timezone(timedelta(hours=8))

# 两张表各自的列名和取值，和现场使用的表一致
TABLE_KINDS = {
    "freemarket": {
        "label": "自由市场读表发消息",
        "date": "发送日期",
        "time": "",
        "text": "发送文本内容",
        "images": "发送图片",
        "sent": "是否已发送",
        "sent_value": "是",
        "group_id": "目标群聊ID",
        "target_type": "发送目标类型",
        "mentions": "",
        "sender": "",
        "error": "",
        "merchant": "商户UID",
        "url_key": "tableSendFreeUrl",
        "bot_key": "tableSendFreeBot",
    },
    "customer": {
        "label": "客服读表发消息",
        "date": "日期",
        "time": "时间",
        "text": "发送的文本内容",
        "images": "发送的图片",
        "sent": "是否已发送",
        "sent_value": "已发送",
        "group_id": "目标群聊ID",
        "target_type": "",
        "mentions": "需要圈出的人",
        "sender": "发送方ID",
        "error": "错误信息",
        "merchant": "",
        "url_key": "tableSendServiceUrl",
        "bot_key": "tableSendServiceBot",
    },
}


def load_bot(db: Database, store, asset_id: int) -> FeishuBot:
    """按资产 ID 取出一个飞书机器人。"""
    from .assets_api import load_feishu_bot
    return load_feishu_bot(db, store, asset_id)


def cell_time(value: Any) -> str:
    """时间列的值转成文字，例如「09:30」。"""
    return cell_text(value).strip()


# ---------- 解析表里的一条记录 ----------

def resolve_base(bot: FeishuBot, url: str) -> tuple[str, str]:
    """从表地址里取出文档标识和数据表标识。地址是 wiki 链接时，先换成它背后的文档标识。"""
    document, table_id = parse_table_url(url)
    if "/wiki/" in url:
        node = bot.request("GET", "/wiki/v2/spaces/get_node?token=" + document).get("node") or {}
        document = str(node.get("obj_token") or "")
        if not document:
            raise FeishuError("无法从知识库地址里解析出多维表")
    return document, table_id


def record_date_ms(value: Any) -> int:
    """日期列的值换成当天零点（北京时间）的毫秒时间戳。日期为空或无法识别时抛出 ValueError。"""
    if isinstance(value, bool) or value in (None, ""):
        raise ValueError("日期不能为空")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        day = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=BEIJING)
        return int(day.timestamp() * 1000)
    return int(float(text))


def scheduled_at(kind: dict, fields: dict) -> datetime:
    """这条记录计划发送的时刻（北京时间）。"""
    day = datetime.fromtimestamp(record_date_ms(fields.get(kind["date"])) / 1000, BEIJING)
    at = dtime(0, 0)
    if kind["time"]:
        text = cell_time(fields.get(kind["time"]))
        if re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?", text) is None:
            raise ValueError("时间不能为空，且必须写成 HH:mm 或 HH:mm:ss")
        at = dtime.fromisoformat(text)
    return datetime.combine(day.date(), at, tzinfo=BEIJING)


def is_sent(kind: dict, fields: dict) -> bool:
    """表里的「是否已发送」是否表示已经发送。只认明确的值，「未发送」不算。"""
    value = fields.get(kind["sent"])
    if value is True:
        return True
    return cell_text(value).strip() in {kind["sent_value"], "是", "已发送", "true"}


def attachments(kind: dict, fields: dict) -> list[dict[str, str]]:
    """附件列里的图片：[{file_token, name}]。"""
    raw = fields.get(kind["images"]) if kind["images"] else None
    raw = [raw] if isinstance(raw, dict) else (raw or [])
    items: list[dict[str, str]] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and str(item.get("file_token") or "").strip():
            items.append({"file_token": str(item["file_token"]), "name": str(item.get("name") or "")})
    return items


MENTION_SPLIT = re.compile(r"[,，;；\s]+")
MENTION_ALL = "__all__"


def mention_ids(kind: dict, fields: dict) -> list[str]:
    """解析「需要圈出的人」，支持明确用户 ID 或单独的全员标记。"""
    if not kind["mentions"]:
        return []
    text = cell_text(fields.get(kind["mentions"]))
    result: list[str] = []
    all_requested = False
    for user_id in MENTION_SPLIT.split(text.strip()):
        if not user_id:
            continue
        lowered = user_id.casefold()
        if lowered in {"all", "@all", "所有人"}:
            all_requested = True
            continue
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", user_id) is None or lowered.startswith(("ou_", "on_", "r:", "s:")):
            raise ValueError("「需要圈出的人」只支持企微用户 ID 或单独的 @all")
        if user_id not in result:
            result.append(user_id)
    if all_requested and result:
        raise ValueError("@all 不能和具体企微用户 ID 同时填写")
    return [MENTION_ALL] if all_requested else result


def target_type_of(kind: dict, fields: dict) -> str:
    """这条记录发到群聊还是私聊。自由市场表按「发送目标类型」判断，没填时按群聊；客服表只有群聊。"""
    raw = cell_text(fields.get(kind["target_type"])).strip().lower() if kind["target_type"] else ""
    if raw in {"群聊", "group", "r"}:
        return "group"
    if raw in {"", "私聊", "private", "s", "单聊"}:
        return "private" if kind["target_type"] else "group"
    raise ValueError("「发送目标类型」只能是私聊或群聊")


# ---------- 每条记录的进度 ----------

def progress_key(kind_name: str, workspace_id: int, base_token: str, table_id: str, record_id: str) -> str:
    """进度表里每条记录的标识：表的种类、分组、文档、数据表和记录 ID。

    带上分组：两个分组打开同一张表时各发各的，进度不会互相影响。换了一张表时旧进度也不会混进来。
    """
    return f"{kind_name}:{workspace_id}:{base_token}:{table_id}:{record_id}"


def load_progress(db: Database, key: str) -> dict[str, Any]:
    row = db.query_one("SELECT * FROM table_send_progress WHERE record_key = ?", (key,))
    return dict(row) if row else {}


def save_progress(db: Database, key: str, **values: Any) -> None:
    """写入或更新一条记录的进度。只改传进来的项，没传的保持原值。"""
    allowed = ("status", "text_sent", "sent_images", "attempts", "error", "sent_at", "account_id", "conversation_id")
    values = {name: value for name, value in values.items() if name in allowed}
    if "sent_images" in values:
        values["sent_images"] = json.dumps(values["sent_images"] or [], ensure_ascii=False)
    if db.query_one("SELECT 1 FROM table_send_progress WHERE record_key = ?", (key,)):
        assignments = {**values, "updated_at": now_ts()}
        db.execute("UPDATE table_send_progress SET " + ", ".join(f"{name} = ?" for name in assignments)
                   + " WHERE record_key = ?", (*assignments.values(), key))
    else:
        values.setdefault("sent_images", "[]")
        db.execute(
            "INSERT INTO table_send_progress (record_key, created_at, updated_at, " + ", ".join(values) + ") VALUES (?, ?, ?, "
            + ", ".join("?" for _ in values) + ")", (key, now_ts(), now_ts(), *values.values()))


def claim(db: Database, key: str) -> bool:
    """领取一条记录：只有把它从「处理中」以外的状态改成「处理中」的那次才返回 True。"""
    return bool(db.execute(
        "UPDATE table_send_progress SET status = 'sending', attempts = attempts + 1, error = '', updated_at = ? "
        "WHERE record_key = ? AND status != 'sending'", (now_ts(), key)))


def release(db: Database, key: str, status: str, error: str = "") -> None:
    db.execute("UPDATE table_send_progress SET status = ?, error = ?, updated_at = ? WHERE record_key = ?",
               (status, error[:500], now_ts(), key))


def sent_images_of(progress: dict) -> list[str]:
    try:
        return list(json.loads(progress.get("sent_images") or "[]"))
    except ValueError:
        return []


@active_task
def expire_stale_sending(db: Database) -> int:
    """服务重启后，「处理中」的记录不会再有人处理，把它们改回等待，并记一次失败。"""
    return db.execute("UPDATE table_send_progress SET status = 'pending', attempts = attempts, updated_at = ? "
                      "WHERE status = 'sending'", (now_ts(),))


def table_ready(bot: FeishuBot, base_token: str, table_id: str, kind: dict) -> None:
    """检查这张表能不能用：需要的列都在。不能时抛出 FeishuError。"""
    names = set(bot.table_fields(base_token, table_id))
    needed = ("date", "time", "text", "images", "sent", "group_id", "mentions", "sender", "error", "target_type", "merchant")
    missing = [kind[name] for name in needed if kind[name] and kind[name] not in names]
    if missing:
        raise FeishuError("表里缺少这些列：" + "、".join(missing))


# ---------- 发送一条记录 ----------

def send_record(bot: FeishuBot, db: Database, kind: dict, account: dict, conversation_id: str,
                fields: dict, key: str, send=None) -> None:
    """发送表里的一条记录：先文字（可以 @ 人），再按顺序发图片。

    每发出一部分就记下进度。中途失败时抛出异常，由调用方记下原因，下次接着发没发完的部分。
    send 是实际发出消息的函数，(动作, 会话 ID, 内容, @ 的人)；不传时用微灵发出。
    """
    send = send or weling_send(account)
    progress = load_progress(db, key)
    at_list = mention_ids(kind, fields)
    if at_list and not conversation_id.startswith("R:"):
        raise ValueError("「需要圈出的人」只支持群聊目标，私聊记录请留空")
    text = cell_text(fields.get(kind["text"])).strip()
    if (text or at_list) and not progress.get("text_sent"):
        if at_list:
            # 指定用户和 @ 全员都从当前群成员快照生成最终 at_list。
            members = wecom.group_members(
                account["node_ip"], int(account["client_id"]), conversation_id,
                http_port=account.get("http_port"))
            member_ids = list(dict.fromkeys(
                str(item.get("userId") or "").strip() for item in members
                if str(item.get("userId") or "").strip()))
            if at_list == [MENTION_ALL]:
                at_list = member_ids
                if not at_list:
                    raise ValueError("目标群没有可 @ 的成员")
            else:
                missing = [user_id for user_id in at_list if user_id not in set(member_ids)]
                if missing:
                    raise ValueError("「需要圈出的人」里有不在群里的成员：" + "、".join(missing))
            send("mention", conversation_id, text or "请查看图片", at_list)
        else:
            send("text", conversation_id, text, [])
        save_progress(db, key, text_sent=1)
        progress["text_sent"] = 1

    done = set(sent_images_of(progress))
    for item in attachments(kind, fields):
        if item["file_token"] in done:
            continue
        raw = bot.download_media(item["file_token"], MAX_ATTACHMENT_BYTES)
        path = image_path(item["file_token"], item["name"])
        path.write_bytes(raw)
        send("image", conversation_id, path, [])
        done.add(item["file_token"])
        save_progress(db, key, sent_images=sorted(done))


def weling_send(account: dict):
    """用这个账号所在的微灵发出消息。"""
    from . import wecom as weling
    node_ip, client_id, http_port = account["node_ip"], int(account["client_id"]), account["http_port"]

    def send(action: str, conversation_id: str, content, at_list: list[str]) -> None:
        if action == "mention":
            weling.send_text_with_mentions(node_ip, client_id, conversation_id, content, at_list, http_port=http_port)
        elif action == "image":
            weling.send_image(node_ip, client_id, conversation_id, content, http_port=http_port)
        else:
            weling.send_text(node_ip, client_id, conversation_id, content, http_port=http_port)
    return send


def image_path(file_token: str, name: str = "") -> Path:
    """一张附件在本机的缓存路径。文件名由 file_token 算出，同一条记录重试时复用同一个文件。"""
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    suffix = Path(name).suffix.lower()
    if suffix not in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
        suffix = ""
    return IMAGE_DIR / ("table-" + hashlib.sha256(file_token.encode("utf-8")).hexdigest()[:32] + suffix)


def due_now(kind: dict, fields: dict, now: datetime) -> bool:
    """这条记录是否到了发送时刻：日期是今天，并且当前时间不早于设定的时间。
    自由市场表没有时间列，日期是今天就发送。"""
    try:
        return now >= scheduled_at(kind, fields)
    except ValueError:
        return False


def free_sender(db: Database, kind: dict, fields: dict, workspace_id: int) -> tuple[dict, str]:
    """自由市场的表没有发送人：由这个分组里能发到这条记录目标的账号发送。

    返回 (账号, 会话 ID)。群聊：目标群在哪个账号的群列表里，就由哪个账号发。群 ID 和账号是一一对应的，
    所以分组里有多个账号时也只有目标群里的账号能发，其余的账号发不出去。
    多个账号都在这个群里时，固定用分组里最前面的那个，一条记录只发一次。
    私聊：哪个账号和「商户UID」之间有私聊会话，就由哪个账号发。

    找不到能发送的账号时抛出 ValueError，说明原因。
    """
    accounts = [dict(row) for row in db.query_all(
        "SELECT a.* FROM accounts a JOIN workspace_accounts wa ON wa.account_id = a.id "
        "WHERE wa.workspace_id = ? AND a.logged_in = 1 ORDER BY a.id", (workspace_id,))]
    if not accounts:
        raise ValueError("这个分组里没有已登录的账号，无法发送")

    if target_type_of(kind, fields) == "group":
        group_id = cell_text(fields.get(kind["group_id"])).strip()
        if not re.fullmatch(r"R:[A-Za-z0-9_-]+", group_id) or len(group_id) > 512:
            raise ValueError("「目标群聊ID」需要是以 R: 开头的群 ID")
        for account in accounts:
            try:
                if group_id in wecom.group_names(account["node_ip"], int(account["client_id"]), account["http_port"]):
                    return account, group_id
            except WelingError:
                # 这个账号的微灵没有响应，换下一个账号
                continue
        raise ValueError("这个分组里的账号都不在「目标群聊ID」对应的群里")

    peer = cell_text(fields.get(kind["merchant"])).strip()
    if not peer:
        raise ValueError("私聊记录需要填写「商户UID」")
    for account in accounts:
        own = str(account["user_id"] or "").strip()
        # 会话按「账号 + 企微真实会话 ID」区分：查这个账号名下和商户的私聊，返回真实会话 ID 作为发送目标
        row = db.query_one(
            "SELECT wecom_conversation_id FROM conversations WHERE conversation_type = 'private' AND account_id = ? "
            "AND wecom_conversation_id IN (?, ?) ORDER BY last_message_at DESC LIMIT 1",
            (account["id"], f"S:{own}_{peer}", f"S:{peer}_{own}"))
        if row:
            # 发送目标用库里这个会话的企微真实会话 ID（和升级前的行为一致）
            return account, row["wecom_conversation_id"]
    raise ValueError("这个分组里的账号和「商户UID」之间都没有私聊会话")


def sender_account(db: Database, kind_name: str, kind: dict, fields: dict, workspace_id: int, settings: dict) -> tuple[dict | None, str, str]:
    """这条记录由哪个账号发送，返回 (账号, 会话 ID, 不能发送的原因)。

    自由市场的表在这里一并确定发到哪个会话；客服表的会话在确定账号之后另查。

    自由市场表没有发送人：由分组里在目标群里的账号发送，见 free_sender。
    客服表有「发送方ID」：填的是哪个账号的企微 ID，就由哪个账号发送；
    不是这个分组里任何账号的记录不属于这里处理，原因记为「跳过」，不写回表里。
    """
    if kind_name == "freemarket":
        account, conversation_id = free_sender(db, kind, fields, workspace_id)
        return account, conversation_id, ""
    sender = cell_text(fields.get(kind["sender"])).strip()
    if not sender:
        return None, "", "「发送方ID」没有填写"
    row = db.query_one(
        "SELECT a.* FROM accounts a JOIN workspace_accounts wa ON wa.account_id = a.id "
        "WHERE wa.workspace_id = ? AND a.user_id = ?", (workspace_id, sender))
    return (dict(row), "", "") if row else (None, "", "跳过")


# ---------- 一轮检查 ----------

def poll_once(db: Database, store, now: datetime | None = None, send=None) -> dict[str, int]:
    """检查所有打开了读表发消息的分组，发送其中到点的记录。返回这轮发送和失败的条数。

    send 是实际发出消息的函数，(动作, 会话 ID, 内容, @ 的人)；不传时用微灵发出。
    """
    if not backend_is_active():
        return {"sent": 0, "failed": 0}
    now = now or datetime.now(BEIJING)
    result = {"sent": 0, "failed": 0}
    for workspace_id, kind_name, settings in polling_workspaces(db) or []:
        kind = TABLE_KINDS[kind_name]
        try:
            counted = poll_workspace(db, store, now, send, workspace_id, kind_name, kind, settings)
        except Exception as exc:
            # 读表失败等整轮的问题：记日志，下一轮再试
            logger.warning("读表发消息出错 分组=%s 功能=%s：%s", workspace_id, kind["label"], exc)
            counted = {"sent": 0, "failed": 0}
        if counted is not None:
            result["sent"] += counted["sent"]
            result["failed"] += counted["failed"]
    return result


@active_task
def polling_workspaces(db: Database) -> list[tuple[int, str, dict]]:
    """打开了读表发消息的分组，以及各自对哪种表打开了：(分组 ID, 表的种类, 设置)。"""
    items: list[tuple[int, str, dict]] = []
    for row in db.query_all("SELECT id, settings FROM workspaces ORDER BY id"):
        try:
            settings = clean_settings(json.loads(row["settings"] or "{}"))
        except ValueError:
            continue
        for kind_name, switch in (("freemarket", "settingTableSendFree"), ("customer", "settingTableSendService")):
            if settings[switch]:
                items.append((int(row["id"]), kind_name, settings))
    return items


def poll_workspace(db: Database, store, now: datetime, send, workspace_id: int, kind_name: str,
                   kind: dict, settings: dict) -> dict[str, int]:
    """处理一个分组的一种表。"""
    counted = {"sent": 0, "failed": 0}
    loaded = read_workspace(db, store, now, kind_name, kind, settings)
    if loaded is None:
        return counted
    bot, base_token, table_id, records = loaded
    for record in records:
        outcome = process_record(db, store, bot, now, send, workspace_id, kind_name, kind, settings,
                                 base_token, table_id, record)
        if outcome == "sent":
            counted["sent"] += 1
        elif outcome == "failed":
            counted["failed"] += 1
    return counted


@active_task
def read_workspace(db: Database, store, now: datetime, kind_name: str, kind: dict, settings: dict):
    """只在生效版本读取飞书表，逐条发送时另行取得处理权。"""
    bot = load_bot(db, store, int(settings[kind["bot_key"]]))
    # 表资产只保存最新地址，定时任务按资产 ID 读取，避免资产改址后继续使用旧缓存
    from .assets_api import load_table_url
    table_asset_key = "tableSendFreeTableId" if kind_name == "freemarket" else "tableSendServiceTableId"
    base_token, table_id = resolve_base(bot, load_table_url(db, int(settings[table_asset_key])))
    table_ready(bot, base_token, table_id, kind)
    today_ms = int(datetime.combine(now.date(), dtime(0), tzinfo=BEIJING).timestamp() * 1000)
    records = bot.records_due_today(base_token, table_id, kind["date"], today_ms)
    return bot, base_token, table_id, records


@active_task
def process_record(db: Database, store, bot: FeishuBot, now: datetime, send, workspace_id: int, kind_name: str,
                   kind: dict, settings: dict, base_token: str, table_id: str, record: dict) -> str:
    """单条记录的领取、发送、进度和异常回写共用一次活动锁。"""
    record_id = str(record.get("record_id") or "")
    fields = record.get("fields") if isinstance(record.get("fields"), dict) else {}
    key = progress_key(kind_name, workspace_id, base_token, table_id, record_id)
    try:
        return handle_record(db, store, bot, now, send, workspace_id, kind_name, kind, settings,
                             base_token, table_id, record, fields, key)
    except Exception as exc:
        reason = str(exc) or exc.__class__.__name__
        # 不确定有没有发出去的失败，不自动重试，等人在表里核对。
        progress = load_progress(db, key)
        if progress.get("status") == "sending":
            release(db, key, "needs_review", reason)
        else:
            release(db, key, "failed", reason)
        if kind["error"]:
            write_error(bot, base_token, table_id, record_id, kind, reason)
        logger.warning("读表发消息失败 记录=%s：%s", record_id, reason)
        return "failed"


def write_error(bot: FeishuBot, base_token: str, table_id: str, record_id: str, kind: dict, reason: str) -> None:
    """把失败原因写进表里的「错误信息」列。"""
    try:
        bot.update_record(base_token, table_id, record_id, {kind["error"]: reason[:500]})
    except FeishuError as exc:
        logger.warning("写入错误信息失败 记录=%s：%s", record_id, exc)


@active_task
def handle_record(db: Database, store, bot: FeishuBot, now: datetime, send, workspace_id: int, kind_name: str,
                  kind: dict, settings: dict, base_token: str, table_id: str, record: dict, fields: dict,
                  key: str) -> str:
    """处理表里的一条记录，返回 sent、failed 或空字符串（这一轮不需要处理）。"""
    record_id = str(record.get("record_id") or "")
    text = cell_text(fields.get(kind["text"])).strip()
    if is_sent(kind, fields) or not record_id or not (text or attachments(kind, fields)):
        return ""
    progress = load_progress(db, key)
    status = str(progress.get("status") or "")
    if status == "sent":
        # 已经发出，但上次没来得及把「是否已发送」写回表里（表里显示未发送），这里补上。
        # 补写失败时保持「已发出」，下一轮再试；不能因此重新发送
        if not is_sent(kind, fields):
            try:
                mark_sent(bot, base_token, table_id, record_id, kind, int(progress.get("sent_at") or now_ts()))
            except Exception as exc:
                logger.warning("读表发消息：补写「是否已发送」失败，稍后重试 记录=%s：%s", record_id, exc)
        return ""
    if status == "target_changed":
        # 发送目标改了，但这条记录已经发出一部分。清空错误信息也不会恢复，避免把内容发给另一个人
        return ""
    if status in {"error_reported", "needs_review"}:
        # 表里的错误信息被人清空了：重新发送。已经发出的部分保留，接着发没发完的。
        # 没有「错误信息」列的表无法这样恢复，这类记录不会自动重发。
        if kind["error"] and not cell_text(fields.get(kind["error"])).strip():
            save_progress(db, key, status="pending", attempts=0, error="")
            status = "pending"
        else:
            return ""
    # 表里写了错误信息（不是本系统写的）：先不发送
    if kind["error"] and cell_text(fields.get(kind["error"])).strip():
        save_progress(db, key, status="error_reported", attempts=0, error=cell_text(fields.get(kind["error"])).strip())
        return ""
    # 刚修改过的记录先等一等，等文字和图片都填完
    if recently_modified(record, now):
        return ""
    if status == "failed" and int(progress.get("attempts") or 0) >= MAX_ATTEMPTS:
        # 自动重试了这么多次都没发出去，把原因写进表里，等人处理
        reason = str(progress.get("error") or "自动发送多次没有成功，请核对后清空错误信息重新发送")
        if kind["error"]:
            write_error(bot, base_token, table_id, record_id, kind, reason)
            save_progress(db, key, status="error_reported")
        logger.warning("读表发消息多次失败，不再自动重试 记录=%s：%s", record_id, reason)
        return ""

    # 没到点的记录先不处理；失败后隔一段时间再试，还在重试间隔内时这一轮不动。
    # 这两个判断放在查账号之前：没到点的记录不需要每轮都去查微灵
    if not due_now(kind, fields, now):
        return ""
    if status == "failed" and int(progress.get("updated_at") or 0) + RETRY_SECONDS > now_ts():
        return ""

    try:
        account, conversation_id, problem = sender_account(db, kind_name, kind, fields, workspace_id, settings)
    except (ValueError, WelingError) as exc:
        return fail(db, bot, base_token, table_id, record_id, kind, key, str(exc))
    if problem == "跳过":
        return ""
    if problem:
        return fail(db, bot, base_token, table_id, record_id, kind, key, problem)
    if not conversation_id:
        try:
            conversation_id = resolve_target(kind, fields, account)
        except (ValueError, WelingError) as exc:
            return fail(db, bot, base_token, table_id, record_id, kind, key, str(exc))

    if not progress:
        save_progress(db, key, status="pending", account_id=account["id"], conversation_id=conversation_id)
    elif (str(progress.get("conversation_id") or "") != conversation_id
          # 进度里记了发送账号时才比较账号；旧版本的进度没有记账号，只比较目标
          or (progress.get("account_id") is not None
              and int(progress.get("account_id") or 0) != int(account["id"]))):
        # 已经发了一部分的记录不能换目标，也不能换发送的账号，否则会把内容发给另一个人或从另一个账号发出
        if progress.get("text_sent") or sent_images_of(progress):
            # 这一种不能靠清空错误信息恢复：目标已经变了，恢复后会把内容发给另一个人
            return fail(db, bot, base_token, table_id, record_id, kind, key, "发送目标改了，但这条记录已经发出一部分，请先核对",
                        status="target_changed")
        save_progress(db, key, account_id=account["id"], conversation_id=conversation_id)

    if not claim(db, key):
        return ""
    try:
        send_record(bot, db, kind, account, conversation_id, fields, key, send)
    except Exception as exc:
        reason = str(exc) or exc.__class__.__name__
        # 文字或图片发出后出错的，不能确定对方收到了多少，不自动重试
        latest = load_progress(db, key)
        uncertain = latest.get("text_sent") or sent_images_of(latest)
        if uncertain:
            # 已经发出一部分：不能自动重试，把原因写进表里让人核对
            release(db, key, "needs_review", reason)
            if kind["error"]:
                write_error(bot, base_token, table_id, record_id, kind, reason)
        else:
            # 什么都没发出去：多半是暂时性的问题（例如微灵没有连上），隔一段时间自动重试，不写进表里
            release(db, key, "failed", reason)
        logger.warning("读表发消息失败 记录=%s：%s", record_id, reason)
        return "failed"
    sent_at = now_ts()
    # 先记下「已发出」，再去回写表格。回写失败时内容已经发出去了，不能因此重发
    save_progress(db, key, status="sent", sent_at=sent_at, error="")
    try:
        # 全部发出后才把表里的「是否已发送」改成已发送
        mark_sent(bot, base_token, table_id, record_id, kind, sent_at)
    except Exception as exc:
        # 表里仍显示未发送，下一轮读到这条记录时会补写（见上面 status == "sent" 的处理）
        logger.warning("读表发消息：消息已发出，但回写「是否已发送」失败，稍后重试 记录=%s：%s", record_id, exc)
    # 把发出的内容记入聊天记录，工作台里能看到。这一步失败不影响发送结果
    try:
        record_sent_message(db, account, conversation_id, fields, kind, record_id)
    except Exception as exc:
        logger.warning("读表发消息：消息已发出，但记入聊天记录失败 记录=%s：%s", record_id, exc)
    return "sent"


def fail(db: Database, bot: FeishuBot, base_token: str, table_id: str, record_id: str, kind: dict,
         key: str, reason: str, status: str = "error_reported") -> str:
    """记录一条不能发送的记录：记下原因，写进表里的「错误信息」。

    状态默认是 error_reported：把表里的错误信息清空后会重新发送。
    发送目标改了的情况用 target_changed：清空错误信息也不会重新发送。
    """
    save_progress(db, key, status=status, error=reason)
    if kind["error"]:
        write_error(bot, base_token, table_id, record_id, kind, reason)
    logger.warning("读表发消息没有发送 记录=%s：%s", record_id, reason)
    return "failed"


def recently_modified(record: dict, now: datetime) -> bool:
    """这条记录最后修改是否还不到 SETTLE_SECONDS 秒。"""
    raw = record.get("last_modified_time")
    try:
        modified = float(raw)
    except (TypeError, ValueError):
        return False
    if modified > 100_000_000_000:
        modified /= 1000
    return now.timestamp() - modified < SETTLE_SECONDS


def resolve_target(kind: dict, fields: dict, account: dict) -> str:
    """客服表目标列填写 R: 群 ID 或裸客户 ID，按发送账号拼出真实会话 ID。"""
    target = cell_text(fields.get(kind["group_id"])).strip()
    if target.startswith("R:"):
        if not re.fullmatch(r"R:[A-Za-z0-9_-]+", target) or len(target) > 512:
            raise ValueError("「目标群聊ID」格式不正确")
        if target not in wecom.group_names(
                account["node_ip"], int(account["client_id"]), account["http_port"]):
            raise ValueError("这个账号所在的群里找不到「目标群聊ID」对应的群")
        return target
    if not target or re.fullmatch(r"[A-Za-z0-9-]{1,128}", target) is None:
        raise ValueError("「目标群聊ID」填写群聊 R: ID 或私聊客户 ID")
    self_id = str(account.get("user_id") or "").strip()
    if re.fullmatch(r"[A-Za-z0-9-]{1,128}", self_id) is None:
        raise ValueError("发送账号没有可用于拼接私聊会话的企微用户 ID")
    return f"S:{self_id}_{target}"


def record_sent_message(db: Database, account: dict, target: str, fields: dict, kind: dict, record_id: str) -> None:
    """把发出的内容记入聊天记录，工作台里能看到这条消息。

    target 是企微的真实发送目标（群 ID 或私聊会话 ID）。聊天记录按「账号 + 真实会话」记账：
    这个账号下还没有这个会话时建一条，已经有时写进已有的那条，不改动它的已读、AI 建议等状态。
    """
    is_group = target.startswith("R:")
    name = ""
    if is_group and not db.query_one(
            "SELECT 1 FROM conversations WHERE account_id = ? AND wecom_conversation_id = ?", (str(account["id"]), target)):
        # 新建的群会话先向微灵查一次群名，查不到时留空，之后收到群消息会再补查
        try:
            name = wecom.group_names(account["node_ip"], int(account["client_id"]), account["http_port"]).get(target, "")
        except WelingError:
            name = ""
    with db.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        conversation = ensure_conversation(connection, account["id"], target, client_id=account["client_id"],
                                           conversation_type="group" if is_group else "private", display_name=name)
        conversation_id = conversation["conversation_id"]
        text = cell_text(fields.get(kind["text"])).strip()
        images = attachments(kind, fields)
        shown = text or (f"[自动发送图片 {len(images)} 张]" if images else "")
        if shown:
            connection.execute(
                "INSERT OR IGNORE INTO messages (message_id, conversation_id, account_id, client_id, conversation_type, "
                "sender_id, sender_name, receiver_id, content, content_type, message_type, event_type, direction, "
                "send_time, received_at, raw_json, image_file, mentions, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'out', ?, ?, ?, NULL, NULL, ?)",
                ("table-send-" + record_id, conversation_id, account["id"], account["client_id"],
                 conversation["conversation_type"], account["user_id"], account["username"] or "",
                 "", shown, "", "text", "", now_ts(), now_ts(),
                 json.dumps({"table_record": record_id}, ensure_ascii=False), now_ts()))
            connection.execute("UPDATE conversations SET last_message = ?, last_message_at = ?, updated_at = ?, "
                               "message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ?",
                               (shown[:200], now_ts(), now_ts(), conversation_id))
        for index, item in enumerate(images):
            name = image_path(item["file_token"], item["name"]).name
            connection.execute(
                "INSERT OR IGNORE INTO messages (message_id, conversation_id, account_id, client_id, conversation_type, "
                "sender_id, sender_name, receiver_id, content, content_type, message_type, event_type, direction, "
                "send_time, received_at, raw_json, image_file, mentions, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'out', ?, ?, ?, ?, NULL, ?)",
                (f"table-send-{record_id}-{index}", conversation_id, account["id"], account["client_id"],
                 conversation["conversation_type"], account["user_id"], account["username"] or "",
                 "", "", "", "image", "", now_ts(), now_ts(),
                 json.dumps({"table_record": record_id}, ensure_ascii=False), name, now_ts()))
            connection.execute("UPDATE conversations SET last_message = ?, last_message_at = ?, updated_at = ?, "
                               "message_version = COALESCE(message_version, 0) + 1 WHERE conversation_id = ?",
                               ("[图片]", now_ts(), now_ts(), conversation_id))


def mark_sent(bot: FeishuBot, base_token: str, table_id: str, record_id: str, kind: dict, sent_at: int) -> None:
    """把表里的「是否已发送」改成已发送。自由市场表还会把「发送日期」改成实际发送的日期。"""
    fields = {kind["sent"]: kind["sent_value"]}
    if kind["error"]:
        fields[kind["error"]] = ""
    bot.update_record(base_token, table_id, record_id, fields)


@active_task
def recover(db: Database) -> None:
    """首次生效或切换生效时，由 main 在活动锁内恢复中断发送。"""
    expire_stale_sending(db)


def on_start(db: Database, store) -> None:
    """每个进程启动一次轮询，生效恢复由 main 单独调用 recover。"""

    def loop() -> None:
        while True:
            try:
                poll_once(db, store)
            except Exception as exc:
                logger.warning("读表发消息后台任务出错：%s", exc)
            time.sleep(POLL_SECONDS)

    threading.Thread(target=loop, daemon=True, name="table-send").start()
