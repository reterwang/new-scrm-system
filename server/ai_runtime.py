"""AI 建议：客户消息到达后向 AI Runtime 请求一条建议回复，由客服决定是否采用。

Runtime 只负责生成建议，不直接发送；请求在后台线程里发出，不拖慢微灵回调。
"""
from __future__ import annotations

import base64
from importlib import import_module
import json
import logging
import threading
import time
import urllib.request
import uuid
from typing import Any

try:
    ai_reply_usage = import_module(".ai_reply_usage", __package__)
except ModuleNotFoundError as exc:
    if exc.name != f"{__package__}.ai_reply_usage":
        raise
    ai_reply_usage = None
from .conversation_identity import wecom_id_of as wecom_id_of_db
from .conversation_identity import wecom_id_of_message
from .db import Database
from .runtime_paths import active_config, active_task, backend_is_active
from .settings import feature_applies_to, workspace_settings_for_account
from .wecom import MEDIA_DIR, WelingError, sniff_image_type

logger = logging.getLogger("qimu.ai")
if ai_reply_usage is None:
    logger.warning("AI 建议统计模块尚未就绪，建议回复功能继续运行")

# 没有选择资产时的默认地址
DEFAULT_RUNTIME_URL = "http://192.168.24.70:18119"
TIMEOUT_SECONDS = 240
HISTORY_LIMIT = 12
# Runtime 对图片的限制：张数、单张字节数、总字节数（都按编码前的实际字节算）
IMAGE_COUNT_LIMIT = 5
IMAGE_BYTE_LIMIT = 8 * 1024 * 1024
IMAGES_TOTAL_LIMIT = 20 * 1024 * 1024
# 只有文字和图片会请求 AI 建议。带 @ 的文字消息微灵标为 rich_text，也算文字
SUGGESTIBLE_TYPES = ("text", "rich_text", "image")

_generation_lock = threading.Lock()
_running_generations: set[tuple[str, str]] = set()
_monitor_started = False


def activation_id() -> str:
    return (active_config().get("backend") or {}).get("activationId", "standalone")



def event_id(conversation_id: str, message_id: str) -> str:
    """同一条客户消息对应固定的事件 ID，Runtime 用它识别重复请求。

    conversation_id 是本系统内部的会话标识。两个客服在同一个群里会收到同一条消息
    （message_id 相同），加上内部标识后各自的事件 ID 不同，不会互相当成重复请求。
    """
    return "event-" + uuid.uuid5(uuid.NAMESPACE_URL, f"{conversation_id}|{message_id}").hex


def image_part(message_id: str, image_file: str) -> dict[str, Any] | None:
    """一张客户图片转为 Runtime 要求的 data URL；文件缺失、格式不支持或过大时返回 None。"""
    try:
        raw = (MEDIA_DIR / image_file).read_bytes()
        _, mime = sniff_image_type(raw)
    except (OSError, WelingError):
        return None
    if len(raw) > IMAGE_BYTE_LIMIT:
        return None
    return {
        "message_id": message_id,
        "mime_type": mime,
        "data_url": f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"),
    }


def attach_images(db: Database, conversation_id: str, message_ids: list[str], budget: dict[str, int]) -> list[dict[str, Any]]:
    """取出这些消息的图片，在剩余额度内从前往后附上。"""
    parts: list[dict[str, Any]] = []
    for message_id in message_ids:
        if budget["count"] >= IMAGE_COUNT_LIMIT:
            break
        row = db.query_one(
            "SELECT image_file FROM messages WHERE message_id = ? AND conversation_id = ? AND image_file IS NOT NULL",
            (message_id, conversation_id),
        )
        part = image_part(message_id, row["image_file"]) if row else None
        if not part:
            continue
        size = (MEDIA_DIR / row["image_file"]).stat().st_size
        if budget["bytes"] + size > IMAGES_TOTAL_LIMIT:
            continue
        budget["count"] += 1
        budget["bytes"] += size
        parts.append(part)
    return parts


def build_request(db: Database, conversation_id: str, message_id: str) -> dict[str, Any]:
    """按 Runtime 的 /api/chat 格式组装一条客户消息和它之前的聊天记录。

    conversation_id 是内部会话标识：两个账号收到同一条消息时 message_id 相同，
    按「内部会话 + message_id」才能找到这个账号下的那一条。
    """
    current = db.query_one(
        "SELECT * FROM messages WHERE conversation_id = ? AND message_id = ? ORDER BY id LIMIT 1",
        (conversation_id, message_id))
    if not current:
        raise RuntimeError("消息不存在")
    history = list(reversed(db.query_all(
        "SELECT message_id, sender_id, sender_name, direction, message_type, content, received_at, send_time "
        "FROM messages WHERE conversation_id = ? AND id < ? AND direction IN ('in','out') "
        "ORDER BY id DESC LIMIT ?",
        (conversation_id, current["id"], HISTORY_LIMIT),
    )))
    # Runtime 按企微账号区分会话，所以传企微账号的稳定 ID 和企微的真实会话 ID
    account = db.query_one("SELECT user_id FROM accounts WHERE id = ?", (int(current["account_id"]),))
    wecom_conversation_id = wecom_id_of_db(db, conversation_id) or conversation_id
    sender_name = current["sender_name"] or current["sender_id"]
    account_id = (account["user_id"] if account else "") or ""

    def body_of(row) -> str:
        return row["content"] or f"[{row['message_type'] or '消息'}]"

    prompt_lines = [
        f"会话类型：{current['conversation_type']}",
        f"发送人：{sender_name}",
        f"当前消息：{body_of(current)}",
        "最近聊天记录：",
    ]
    for row in history:
        prompt_lines.append(f"- {row['sender_name'] or row['sender_id'] or row['direction']}: {body_of(row)}")

    request: dict[str, Any] = {
        "conversation": {
            # Runtime 身份保持企微的真实会话 ID 和账号的企微 user_id，和旧系统一致
            "conversation_id": wecom_conversation_id,
            "conversation_type": current["conversation_type"],
            "account_id": account_id,
            # 生成与反馈使用同一个稳定绑定，不随账号换电脑或红绿切换改变。
            "binding_id": f"qimu-{account_id or current['account_id']}",
        },
        "sender": {"sender_id": current["sender_id"], "sender_name": sender_name},
        "current_message": {
            "content": body_of(current),
            "message_ids": [message_id],
            "event_id": event_id(conversation_id, message_id),
            "is_followup": False,
        },
        "recent_messages": [{
            "message_id": row["message_id"],
            "sender_id": row["sender_id"],
            "sender_name": row["sender_name"],
            "direction": row["direction"],
            "message_type": row["message_type"] or "text",
            "content": body_of(row),
            "received_at": row["received_at"],
            "send_time": row["send_time"],
        } for row in history],
        "active_issue": None,
        "prompt_context": "\n".join(prompt_lines),
    }

    # 客户发来的图片随请求发给 Runtime：当前消息的图片优先，历史图片从新到旧用剩余额度
    budget = {"count": 0, "bytes": 0}
    images = attach_images(db, conversation_id, [message_id], budget)
    if images:
        request["current_message"]["images"] = images
    history_image_ids = [row["message_id"] for row in reversed(history) if row["message_type"] == "image"]
    for part in attach_images(db, conversation_id, history_image_ids, budget):
        for item in request["recent_messages"]:
            if item["message_id"] == part["message_id"]:
                item["images"] = [part]
    if budget["count"]:
        request["input_format"] = "multimodal_v1"
    return request


def runtime_url(db: Database) -> str:
    """AI 建议使用的服务地址，来自通用设置；没有配置时用默认地址。"""
    row = db.query_one("SELECT value FROM general_settings WHERE key = 'runtimeUrl'")
    return (row["value"] if row else "") or DEFAULT_RUNTIME_URL


@active_task
def prepare_suggestion(db: Database, conversation_id: str, message_id: str):
    """在处理权内读取仍待生成的上下文，模型响应等待留在锁外。"""
    current = db.query_one(
        "SELECT 1 FROM conversations WHERE conversation_id = ? "
        "AND suggestion_message_id = ? AND suggestion_status = 'pending'",
        (conversation_id, message_id),
    )
    if not current:
        return False
    generation = activation_id()
    base_url = runtime_url(db).rstrip("/")
    request_body = build_request(db, conversation_id, message_id)
    if ai_reply_usage is not None:
        ai_reply_usage.capture_request(db, conversation_id, message_id, request_body, base_url)
    body = json.dumps(request_body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        base_url + "/api/chat", data=body, method="POST",
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    return request, base_url, generation


def request_suggestion(db: Database, conversation_id: str, message_id: str, *, request=None) -> dict | None:
    """在锁外等待 AI 响应，外部只生成建议；建议落库另行检查处理权。"""
    if request is None:
        prepared = prepare_suggestion(db, conversation_id, message_id)
        if not prepared:
            return None
        request, _, _ = prepared
    if not backend_is_active():
        return None
    # 不走系统代理，与旧管理器一致
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            data = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"AI Runtime 调用失败：{exc}") from exc
    if not isinstance(data, dict):
        raise RuntimeError("AI Runtime 返回的内容不是 JSON 对象")
    return data


def save_reply_images(base_url: str, trace_id: str, images: list[dict[str, Any]]) -> list[str]:
    """AI 服务的回复带图片时，把图片下载到 data/media，返回存成的文件名。"""
    saved: list[str] = []
    for index, image in enumerate(images or []):
        if not backend_is_active():
            break
        request = urllib.request.Request(base_url + image.get("url", ""), method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=30) as response:
                raw = response.read()
            extension, _ = sniff_image_type(raw)
        except (OSError, WelingError) as exc:
            logger.warning("下载 AI 回复图片失败 trace=%s: %s", trace_id, exc)
            continue
        image_file = f"ai-{trace_id}-{index}{extension}"
        if save_reply_image(image_file, raw):
            saved.append(image_file)
    return saved


@active_task
def save_reply_image(image_file: str, raw: bytes) -> bool:
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    (MEDIA_DIR / image_file).write_bytes(raw)
    return True


def would_process(db: Database, message: dict[str, Any]) -> bool:
    """AI 建议回复是否会处理这条消息：只做判断，不发请求。

    每次调用都重新读取这个账号所属分组的设置，所以分组设置保存后立即生效，不需要重启服务。
    """
    if message["direction"] != "in" or message["message_type"] not in SUGGESTIBLE_TYPES or not message["message_id"]:
        return False
    settings = workspace_settings_for_account(db, message["account_id"], with_whitelist=True)
    # 作用范围决定 AI 建议处理哪些会话：私聊、全部群聊，或白名单里的群。按企微的真实会话 ID 判断
    return bool(settings["settingAi"]) and feature_applies_to(settings, "aiScope", wecom_id_of_message(message))


@active_task
def on_new_message(db: Database, message: dict[str, Any]) -> None:
    """客户发来新消息后，为它启动一次 AI 建议；不满足条件时什么都不做。

    message 是接收消息时得到的字典：conversation_id 是内部会话标识，message_id 是原始消息 ID。
    """
    if not would_process(db, message):
        return
    conversation_id = message["conversation_id"]
    message_id = message["message_id"]
    with db.transaction():
        current = db.query_one(
            "SELECT c.suggestion_message_id, c.suggestion_status, previous.id AS previous_id "
            "FROM conversations c LEFT JOIN messages previous "
            "ON previous.conversation_id = c.conversation_id AND previous.message_id = c.suggestion_message_id "
            "WHERE c.conversation_id = ?", (conversation_id,),
        )
        incoming = db.query_one(
            "SELECT id FROM messages WHERE conversation_id = ? AND message_id = ?",
            (conversation_id, message_id),
        )
        if not current or not incoming:
            return
        if current["previous_id"] is not None and current["previous_id"] > incoming["id"]:
            return
        if ai_reply_usage is not None:
            ai_reply_usage.register(db, conversation_id, message_id)
        if current["suggestion_message_id"] == message_id:
            if current["suggestion_status"] != "pending":
                return
        else:
            db.execute(
                "UPDATE conversations SET suggestion_status = 'pending', suggestion = '', suggestion_action = NULL, "
                "suggestion_images = NULL, suggestion_message_id = ? WHERE conversation_id = ?",
                (message_id, conversation_id),
            )
        db.after_commit(lambda: start_generation(db, conversation_id, message_id))


def start_generation(db: Database, conversation_id: str, message_id: str) -> None:
    """提交后领取本进程的线程名额，切回时复用仍在等待的线程。"""
    key = (conversation_id, message_id)
    with _generation_lock:
        if key in _running_generations:
            return
        _running_generations.add(key)
    try:
        threading.Thread(target=generate_after_image, args=(db, conversation_id, message_id),
                         daemon=True, name="ai-suggestion").start()
    except BaseException:
        with _generation_lock:
            _running_generations.discard(key)
        raise


def on_start(db: Database) -> None:
    """低频补扫已提交的待生成建议，线程启动失败后仍可继续恢复。"""
    global _monitor_started
    with _generation_lock:
        if _monitor_started:
            return
        _monitor_started = True
    try:
        threading.Thread(target=monitor_pending, args=(db,), daemon=True, name="ai-recovery").start()
    except BaseException:
        with _generation_lock:
            _monitor_started = False
        raise


def monitor_pending(db: Database) -> None:
    while True:
        time.sleep(5)
        try:
            recover(db)
        except Exception:
            logger.exception("AI 待生成建议扫描失败")


@active_task
def recover(db: Database) -> None:
    """只恢复已原子提交 AI 分发登记的待生成建议，历史数据不补跑。"""
    with db.transaction():
        rows = db.query_all(
            "SELECT c.conversation_id, c.suggestion_message_id FROM conversations c "
            "JOIN messages m ON m.conversation_id = c.conversation_id "
            "AND m.message_id = c.suggestion_message_id "
            "WHERE c.suggestion_status = 'pending' AND EXISTS ("
            "SELECT 1 FROM message_dispatch d WHERE d.message_row_id = m.id "
            "AND d.feature = 'ai' AND d.status = 'done')",
        )
        for row in rows:
            conversation_id, message_id = row["conversation_id"], row["suggestion_message_id"]
            db.after_commit(lambda c=conversation_id, m=message_id: start_generation(db, c, m))


def wait_for_image(db: Database, conversation_id: str, message_id: str, seconds: int = 20) -> bool:
    """客户发来的是图片时，先等图片下载完成，AI 才能看到它。

    图片由另一个后台任务下载，刚收到消息时通常还没准备好。最多等 seconds 秒。
    按「内部会话 + message_id」找到这个账号下的那条消息。
    """
    for _ in range(seconds * 2):
        pending = image_pending(db, conversation_id, message_id)
        while pending is None:
            time.sleep(0.5)
            pending = image_pending(db, conversation_id, message_id)
        if not pending:
            return True
        time.sleep(0.5)
    return True


@active_task
def image_pending(db: Database, conversation_id: str, message_id: str) -> bool:
    """等图时每次查询单独取得处理权，sleep 不占活动锁。"""
    row = db.query_one("SELECT message_type, image_file FROM messages "
                       "WHERE conversation_id = ? AND message_id = ? ORDER BY id LIMIT 1", (conversation_id, message_id))
    return bool(row and row["message_type"] == "image" and not row["image_file"])


def generate_after_image(db: Database, conversation_id: str, message_id: str) -> None:
    """等待和模型调用在锁外，处理权切回后同一个线程继续待办。"""
    try:
        try:
            wait_for_image(db, conversation_id, message_id)
        except Exception as exc:
            while generation_failed(db, conversation_id, message_id, exc) is None:
                time.sleep(0.5)
            return
        while generate(db, conversation_id, message_id) is None:
            time.sleep(0.5)
    finally:
        with _generation_lock:
            _running_generations.discard((conversation_id, message_id))


def generate(db: Database, conversation_id: str, message_id: str) -> bool | None:
    """模型请求在锁外等待，落库时核对当前 activation 和待生成消息。"""
    generation = None
    try:
        prepared = prepare_suggestion(db, conversation_id, message_id)
        if prepared is None:
            return None
        if prepared is False:
            return True
        request, base_url, generation = prepared
        result = request_suggestion(db, conversation_id, message_id, request=request)
        if result is None:
            return None
        images = save_reply_images(base_url, result.get("trace_id") or "", result.get("reply_images") or [])
        saved = save_suggestion(db, conversation_id, message_id, result, images, generation=generation)
    except Exception as exc:
        saved = generation_failed(db, conversation_id, message_id, exc, generation=generation)
    return True if saved else None


@active_task
def save_suggestion(db: Database, conversation_id: str, message_id: str, result: dict, images: list[str],
                    *, generation: str | None = None) -> bool:
    """切回前发起的请求不能覆盖本次 activation 的建议。"""
    if generation is not None and generation != activation_id():
        return False
    with db.transaction():
        status = "ready"
        if ai_reply_usage is not None:
            record_id = ai_reply_usage.generated(db, conversation_id, message_id, result, images)
            record = db.query_one("SELECT status FROM ai_reply_records WHERE record_id = ?", (record_id,)) if record_id else None
            if record and record["status"] in {"direct", "modified", "unused"}:
                status = "dismissed"
        db.execute(
            "UPDATE conversations SET suggestion_status = ?, suggestion = ?, suggestion_action = ?, "
            "suggestion_images = ? WHERE conversation_id = ? AND suggestion_message_id = ? "
            "AND suggestion_status = 'pending'",
            (status, (result.get("reply") or "").strip(), result.get("final_action") or "", json.dumps(images),
             conversation_id, message_id),
        )
    return True


@active_task
def generation_failed(db: Database, conversation_id: str, message_id: str, exc: Exception,
                      *, generation: str | None = None) -> bool:
    if generation is not None and generation != activation_id():
        return False
    logger.warning("AI 建议生成失败 message=%s: %s", message_id, exc)
    with db.transaction():
        if ai_reply_usage is not None:
            ai_reply_usage.failed(db, conversation_id, message_id, str(exc))
        db.execute(
            "UPDATE conversations SET suggestion_status = 'failed' "
            "WHERE conversation_id = ? AND suggestion_message_id = ? AND suggestion_status = 'pending'",
            (conversation_id, message_id),
        )
    return True
