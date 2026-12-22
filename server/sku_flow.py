"""SKU 补全：识别客户消息里的产品，补全品牌、型号和属性，写入求购表并提醒客服。

流程和自由市场系统一致：客户连续发来的消息先合批（等 15 秒没有新消息），一批处理一次：
识别商品 → 查商品目录 → 生成补全结果 → 写入求购表 → 往飞书通知群发一张卡片并 @ 客服。
识别、查目录、生成这三步的逻辑在 server/sku/ 目录里，商品目录是工程根目录 excel/ 下的表格。

补全结果不改动客户的原话，也不会发给客户。写入求购表只新增记录，不修改也不删除已有记录。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from functools import partial
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .conversation_identity import wecom_id_of, wecom_id_of_message, workspace_link
from .db import Database, now_ts
from .runtime_paths import active_task, backend_is_active
from .feishu import FeishuBot, FeishuError
from .settings import feature_applies_to, workspace_settings_for_account
from .sku import message as product_message
from .sku.completion import FieldCompletionService
from .sku.normalizer import CatalogCache, ChatCompletionClient, ModelRequestError
from .sku.records import ATTRIBUTES, _capacity_variants, _cell_text, _mention_fields, _received_fields
from .whitelist import parse_table_url

logger = logging.getLogger("qimu.sku")

BASE_DIR = Path(__file__).resolve().parent.parent
CATALOG = CatalogCache(BASE_DIR)
# 客户连续发消息时，等这么久没有新消息才把这一批一起处理
QUIET_SECONDS = 15
# 补全结果的状态是这些值之一时，表示没有完成
FAILURE_STATUSES = {"unavailable", "failed", "error", "timeout", "disabled", "pending", "generating"}
# 一张卡片里最多显示这么多条原文和补全结果
CARD_ROWS_LIMIT = 12
# 写表或发通知失败后，隔多久再试（秒）
RETRY_DELAY = 60
# 模型服务的超时时间（秒），和旧系统一致
MODEL_TIMEOUT_SECONDS = 180
# 没有填写模型时使用的模型，和旧系统现场使用的一致
DEFAULT_MODEL = "deepseek-v4-flash"


@active_task
def completion_client(db: Database, store, settings: dict):
    """在处理权内读取模型资产，耗时的模型调用使用已准备好的客户端。"""
    from .assets_api import load_ai_asset
    api_url, api_key = load_ai_asset(db, store, int(settings["skuAsset"]))
    return ChatCompletionClient(api_url, settings["skuModel"] or DEFAULT_MODEL,
                                {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                                timeout=MODEL_TIMEOUT_SECONDS)


def model_call(operation, *args, **kwargs):
    """每次模型请求前重查生效状态，网络等待不占活动锁。"""
    if not backend_is_active():
        raise RuntimeError("当前后端未生效，停止 SKU 模型请求")
    return operation(*args, **kwargs)


def complete(text: str, db: Database, store, settings: dict, *, client=None) -> dict | None:
    """在锁外补全一批消息，模型参数和目录处理保持原值。"""
    client = client if client is not None else completion_client(db, store, settings)
    if client is None or not backend_is_active():
        return None
    return FieldCompletionService(CATALOG).generate(
        text, directory="excel", generate=partial(model_call, client.generate), interpret=partial(model_call, client.interpret))


# ---------- 求购表 ----------

# 客户维度表和求购表在同一个多维表里：用群 ID 查出这个群的 uid
MAPPING_TABLE = "tblA3VYjWdCD6lCH"
# 写入前检查这些列都在表里，并且类型没有变
REQUIRED_COLUMNS = ("日期", "时间", "uid", "群id", "类目", "品牌", "型号", *ATTRIBUTES, "原文描述", "同步标识")


def group_uid(bot: FeishuBot, base_token: str, group_id: str) -> str:
    """用群 ID 在客户维度表里查出这个群的 uid。查不到时记为「缺失」，和旧系统一致。"""
    uids: set[str] = set()
    for record in bot.search_records(base_token, MAPPING_TABLE, "群id", group_id):
        fields = record.get("fields")
        if not isinstance(fields, dict) or _cell_text(fields.get("群id")) != group_id:
            raise FeishuError("客户维度表返回的群 ID 与要查的不一致")
        value = _cell_text(fields.get("uid"))
        if value:
            uids.add(value)
    if len(uids) > 1:
        raise FeishuError(f"群 {group_id} 在客户维度表里对应多个不同的 uid")
    return next(iter(uids)) if uids else "缺失"


def write_record(bot: FeishuBot, base_token: str, table_id: str, fields: dict) -> str:
    """往求购表新增一条记录。写入前先按「同步标识」查找，已有同样的记录就不再新增。"""
    existing = next(iter(bot.search_records(base_token, table_id, "同步标识", fields["同步标识"])), None)
    if existing:
        return str(existing.get("record_id") or "")
    return bot.create_record(base_token, table_id, fields)


def table_ready(bot: FeishuBot, base_token: str, table_id: str) -> None:
    """检查求购表能不能写：需要的列都在，并且类型没有变。不能写时抛出 FeishuError。"""
    url = f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields"
    fields = {_cell_text(item.get("field_name")): item for item in bot._pages(url, {"page_size": "100"})}
    missing = [name for name in REQUIRED_COLUMNS if name not in fields]
    if missing:
        raise FeishuError("求购表缺少字段：" + "、".join(missing))
    types = {"日期": {1, 5}, "类目": {1, 3}}
    bad = [name for name in REQUIRED_COLUMNS if fields[name].get("type") not in types.get(name, {1})]
    if bad:
        raise FeishuError("求购表这些列的类型变了：" + "、".join(bad))


def resolve_table(bot: FeishuBot, url: str) -> tuple[str, str]:
    """从求购表地址里取出文档标识和数据表标识。地址是从知识库复制时，先换成它背后的多维表。"""
    document, table_id = parse_table_url(url)
    if "/wiki/" in url:
        node = bot.request("GET", "/wiki/v2/spaces/get_node?token=" + document).get("node") or {}
        document = str(node.get("obj_token") or "")
        if not document:
            raise FeishuError("无法从知识库地址里解析出求购表")
    return document, table_id




# ---------- 通知卡片 ----------

def md(value: Any, limit: int = 4000) -> str:
    """转成卡片里的文字：转义特殊字符，换行显示成换行。"""
    text = str(value if isinstance(value, str) else "")[:limit]
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = re.sub(r"[\*~>\[\]\(\)#:_`]", lambda match: f"&#{ord(match.group(0))};", text)
    return text.replace("\n", "<br>")


def product_result(mention: dict) -> str:
    """一个商品补全后的描述。"""
    normalized = str(mention.get("normalized_text") or "")[:1200].strip()
    if normalized:
        return normalized
    fields = [item for item in mention.get("fields") or [] if isinstance(item, dict) and isinstance(item.get("value"), str)]
    model = next((item["value"] for item in fields if item.get("name") == "型号名称"), "")
    brand = str(mention.get("brand") or "")[:120].strip()
    values = [brand, model]
    values.extend(item["value"] for item in fields if item.get("name") not in {
        "品牌名称", "型号名称", "系列名称", "一级类目名称", "二级类目名称", "三级类目名称",
    } and not str(item.get("name") or "").endswith("ID"))
    parts = []
    for value in values:
        value = value.strip()
        if value and value.casefold().replace(" ", "") not in "".join(parts).casefold().replace(" ", ""):
            parts.append(value)
    return " ".join(parts) if model else "暂未提供逐项补全结果"


def product_failure(reason: str) -> str:
    if "连接失败或超时" in reason:
        return "补全服务连接失败或超时，请人工核对"
    if "超时" in reason or "总耗时" in reason:
        return "补全超时，请人工核对"
    if "连接失败" in reason:
        return "补全服务连接失败，请人工核对"
    if "完整文本" in reason or "响应" in reason:
        return "补全结果不完整，请人工核对"
    return "暂未完成，请人工核对"


def card_rows(batch: dict) -> tuple[list[dict], list[str]]:
    """卡片里的表格行和提示。"""
    rows: list[dict] = []
    notices: list[str] = []
    if batch.get("has_products") is None and batch.get("status") in FAILURE_STATUSES:
        notices.append("本批商品识别未完成，不能判断是否有商品；" + product_failure(str(batch.get("reason") or "")))
        return rows, notices
    for mention in batch.get("mentions") or []:
        source = str(mention.get("text") or "")[:1000].strip()
        if not source:
            continue
        normalized = (product_failure(str(batch.get("reason") or "")) if batch.get("status") in FAILURE_STATUSES
                      else product_result(mention))
        rows.append({"original_description": source, "normalized_text": normalized})
        if len(rows) >= CARD_ROWS_LIMIT:
            break
    return rows, notices


def notification_card(batch: dict, messages: list[dict], at_open_ids: list[str], workspace_url: str) -> dict:
    """通知群的卡片：@ 的人、客户的原话、每个商品的补全结果、打开工作台的按钮。"""
    mentions = " ".join(f'<at id={open_id}></at>' for open_id in at_open_ids)
    lines = [f"{index}. {md(item['sender'])}：{md(item['content'])}"
             for index, item in enumerate(messages, 1)]
    elements: list[dict] = []
    if mentions:
        elements.append({"tag": "markdown", "content": mentions})
    elements.append({"tag": "column_set", "background_style": "blue-50", "columns": [
        {"tag": "column", "width": "weighted", "weight": 1, "elements": [
            {"tag": "markdown", "content": f"**客户消息（{len(lines)} 条）**\n" + "<br>".join(lines)},
        ]},
    ]})
    rows, notices = card_rows(batch)
    if rows:
        elements.append({"tag": "markdown", "content": "**产品识别与补全**"})
        elements.append({"tag": "table", "columns": [
            {"name": "original_description", "display_name": "原文描述", "data_type": "text"},
            {"name": "normalized_text", "display_name": "产品补全结果", "data_type": "text"},
        ], "rows": rows})
    elements.extend({"tag": "markdown", "content": notice} for notice in notices)
    if workspace_url:
        elements.append({"tag": "button", "type": "default", "width": "fill",
                         "text": {"tag": "plain_text", "content": "打开对应工作台会话"},
                         "behaviors": [{"type": "open_url", "default_url": workspace_url}]})
    return {"schema": "2.0", "config": {"width_mode": "default", "enable_forward": False},
            "header": {"title": {"tag": "plain_text", "content": "求购提醒 · 客户消息"}, "template": "blue"},
            "body": {"elements": elements}}


# ---------- 主流程 ----------

def would_process(db: Database, message: dict[str, Any]) -> bool:
    """SKU 补全是否会处理这条消息：只做判断，不加入批次。

    每次调用都重新读取这个账号所属分组的设置，所以分组设置保存后立即生效，不需要重启服务。
    """
    content = (message["content"] or "").strip()
    # 只处理文字消息。带 @ 的文字消息微灵标为 rich_text，也算文字
    if message["direction"] != "in" or message["message_type"] not in ("text", "rich_text") or not message["message_id"] or not content:
        return False
    settings = workspace_settings_for_account(db, message["account_id"], with_whitelist=True)
    # 作用范围决定 SKU 补全处理哪些会话：私聊、全部群聊，或白名单里的群。按企微的真实会话 ID 判断
    return bool(settings["settingSku"]) and feature_applies_to(settings, "skuScope", wecom_id_of_message(message))


@active_task
def on_new_message(db: Database, message: dict[str, Any]) -> None:
    """客户发来一条文字消息后，把它加入这个会话正在积累的批次。不满足条件时什么都不做。"""
    if not would_process(db, message):
        return
    content = (message["content"] or "").strip()
    conversation_id = message["conversation_id"]
    item = {"message_id": message["message_id"], "sender": message["sender_name"] or message["sender_id"] or "",
            "content": content}
    now = now_ts()
    # 查找等待中的批次和往里面追加消息放在同一个事务里：
    # 后台先领走了这一批，这里就查不到它，新消息另起一批；这里先追加了，后台领取时会看到推后的等待时间
    with db.transaction() as connection:
        row = connection.execute(
            "SELECT id, messages, message_ids FROM sku_batches WHERE conversation_id = ? AND status = 'waiting'",
            (conversation_id,)).fetchone()
        if row:
            connection.execute(
                "UPDATE sku_batches SET messages = ?, message_ids = ?, ready_at = ?, updated_at = ? WHERE id = ? AND status = 'waiting'",
                (json.dumps(json.loads(row["messages"]) + [item], ensure_ascii=False),
                 json.dumps(json.loads(row["message_ids"]) + [message["message_id"]], ensure_ascii=False),
                 now + QUIET_SECONDS, now, row["id"]))
            return
        connection.execute(
            "INSERT INTO sku_batches (conversation_id, account_id, message_ids, messages, ready_at, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'waiting', ?, ?)",
            (conversation_id, int(message["account_id"]), json.dumps([message["message_id"]]),
             json.dumps([item], ensure_ascii=False), now + QUIET_SECONDS, now, now),
        )


@active_task
def due_batches(db: Database) -> list:
    """到了处理时间、还没有完成的批次。"""
    return db.query_all(
        "SELECT * FROM sku_batches WHERE status IN ('waiting', 'failed') AND next_attempt_at <= ? AND ready_at <= ? "
        "ORDER BY ready_at, id LIMIT 20", (now_ts(), now_ts()))


def process_once(db: Database, store) -> int:
    """处理一批到期的批次。返回这次处理了多少批。"""
    if not backend_is_active():
        return 0
    processed = 0
    for row in due_batches(db) or []:
        processed += process_batch(db, store, row) or 0
    return processed


def process_batch(db: Database, store, row) -> int:
    """短操作领取，锁外等待模型，再核对领取令牌后落库和外发。"""
    prepared = prepare_batch(db, store, row)
    if prepared is None:
        return 0
    current, settings, client = prepared
    try:
        if client is not None:
            message_text = "\n".join(item["content"] for item in json.loads(current["messages"])).strip()
            try:
                result = complete(message_text, db, store, settings, client=client)
            except Exception as exc:
                raise RuntimeError(f"补全失败：{exc}") from exc
            if result is None:
                return 1
            saved = save_result(db, current, result)
            if saved is None:
                return 1
            current = saved
        handle(db, store, current)
    except Exception as exc:
        fail_batch(db, current, exc)
    return 1


@active_task
def prepare_batch(db: Database, store, row):
    """领取时生成独立令牌，消息快照和模型资产只在处理权内读取。"""
    now = now_ts()
    claim_token = uuid.uuid4().hex
    with db.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        claimed = connection.execute(
            "UPDATE sku_batches SET status = 'processing', claim_token = ?, updated_at = ? "
            "WHERE id = ? AND status IN ('waiting', 'failed') AND ready_at <= ? AND next_attempt_at <= ?",
            (claim_token, now, row["id"], now, now)).rowcount
        current = connection.execute("SELECT * FROM sku_batches WHERE id = ?", (row["id"],)).fetchone() if claimed else None
    if not claimed:
        return None
    current = dict(current)
    try:
        settings = workspace_settings_for_account(db, int(current["account_id"]), with_whitelist=True)
        applies = bool(settings["settingSku"]) and feature_applies_to(
            settings, "skuScope", wecom_id_of(db, current["conversation_id"]) or "")
        client = completion_client(db, store, settings) if applies and not current["result"] else None
        return current, settings, client
    except Exception as exc:
        fail_batch(db, current, exc)
        return None


def claimed_batch(db: Database, row) -> dict | None:
    """由受保护的调用者读取仍属于本次领取、消息快照相同的批次。"""
    snapshot = dict(row)
    if not snapshot.get("claim_token"):
        return None
    current = db.query_one(
        "SELECT * FROM sku_batches WHERE id = ? AND status = 'processing' AND claim_token = ? "
        "AND message_ids = ? AND messages = ?",
        (snapshot["id"], snapshot["claim_token"], snapshot["message_ids"], snapshot["messages"]))
    return dict(current) if current else None


@active_task
def save_result(db: Database, row, result: dict) -> dict | None:
    """过期模型结果无法覆盖恢复后重新领取的批次。"""
    with db.connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        saved = connection.execute(
            "UPDATE sku_batches SET result = ?, updated_at = ? WHERE id = ? AND status = 'processing' "
            "AND claim_token = ? AND message_ids = ? AND messages = ?",
            (json.dumps(result, ensure_ascii=False), now_ts(), row["id"], row["claim_token"],
             row["message_ids"], row["messages"])).rowcount
        current = connection.execute("SELECT * FROM sku_batches WHERE id = ?", (row["id"],)).fetchone() if saved else None
    return dict(current) if current else None


@active_task
def fail_batch(db: Database, row, exc: Exception) -> None:
    """只更新这次领取的失败状态，旧模型异常不能改写新领取。"""
    with db.connection() as connection:
        failed = connection.execute(
            "UPDATE sku_batches SET status = 'failed', claim_token = '', error = ?, attempts = attempts + 1, "
            "next_attempt_at = ?, updated_at = ? WHERE id = ? AND status = 'processing' "
            "AND claim_token = ? AND message_ids = ? AND messages = ?",
            (str(exc)[:500], now_ts() + RETRY_DELAY, now_ts(), row["id"], row["claim_token"],
             row["message_ids"], row["messages"])).rowcount
    if failed:
        logger.warning("SKU 补全批次处理失败 id=%s: %s", row["id"], exc)


@active_task
def recover(db: Database) -> None:
    """首次生效或切换生效时，由 main 在活动锁内恢复中断批次。"""
    db.execute("UPDATE sku_batches SET status = 'failed', claim_token = '', updated_at = ? WHERE status = 'processing'", (now_ts(),))


def on_start(db: Database, store) -> None:
    """每个进程启动一次轮询，生效恢复由 main 单独调用 recover。"""

    def loop() -> None:
        while True:
            try:
                processed = process_once(db, store)
            except Exception as exc:
                logger.warning("SKU 补全后台任务出错：%s", exc)
                processed = 0
            time.sleep(0.2 if processed else 1)

    threading.Thread(target=loop, daemon=True, name="sku-worker").start()


@active_task
def handle(db: Database, store, row) -> None:
    """核对当前领取后，使用已有补全结果写表和通知，模型等待在锁外。"""
    current = claimed_batch(db, row)
    if current is None:
        return
    row = current
    batch_id = int(row["id"])
    conversation_id = row["conversation_id"]
    account_id = int(row["account_id"])
    messages = json.loads(row["messages"])
    message_ids = json.loads(row["message_ids"])
    # 处理时再读一次设置：等待期间分组可能改了设置。作用范围按企微的真实会话 ID 判断
    settings = workspace_settings_for_account(db, account_id, with_whitelist=True)
    if not settings["settingSku"] or not feature_applies_to(settings, "skuScope", wecom_id_of(db, conversation_id) or ""):
        db.execute("UPDATE sku_batches SET status = 'done', claim_token = '', error = '', updated_at = ? WHERE id = ?", (now_ts(), batch_id))
        return

    # 补全已在锁外完成并按领取令牌保存；重试时沿用已有结果。
    if not row["result"]:
        raise RuntimeError("SKU 批次尚未保存补全结果")
    result = json.loads(row["result"])
    batch = product_message.build_product_completion_batch(result, message_ids)
    # 没有识别出商品：这批正常结束，不写入求购表，也不发通知
    if batch is None:
        db.execute("UPDATE sku_batches SET status = 'done', claim_token = '', error = '', updated_at = ? WHERE id = ?", (now_ts(), batch_id))
        return

    # 2. 写入求购表：每个商品一条记录。没有商品时不写
    if not row["written"]:
        written = write_requests(db, store, settings, conversation_id, account_id, batch, messages)
        db.execute("UPDATE sku_batches SET written = ?, updated_at = ? WHERE id = ?", (written, now_ts(), batch_id))

    # 3. 发通知。失败不影响已经写入的记录
    if not row["notified"]:
        sent = send_notification(db, store, settings, conversation_id, account_id, batch, messages)
        db.execute("UPDATE sku_batches SET notified = ?, updated_at = ? WHERE id = ?", (sent, now_ts(), batch_id))

    db.execute("UPDATE sku_batches SET status = 'done', claim_token = '', error = '', updated_at = ? WHERE id = ?", (now_ts(), batch_id))


def sync_key(account_id: int, wecom_conversation_id: str, message_ids: list[str], identity: list) -> str:
    """求购表「同步标识」：由账号、会话、这批消息和商品身份算出，和自由市场系统的算法一致。

    会话用企微的真实会话 ID，消息用原始的消息 ID：这两项和旧系统、以及升级前已经写入求购表的记录
    相同，所以同一批消息算出的标识不变，不会重复写入求购表。
    同一批消息里的同一个商品只对应一个标识。写入前按它查找，重启或重试都不会重复写入。
    """
    material = [str(account_id), wecom_conversation_id, sorted(set(message_ids)), identity]
    encoded = json.dumps(material, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def load_bot(db: Database, store, asset_id: int) -> FeishuBot:
    """按资产 ID 取出一个飞书机器人。"""
    from .assets_api import load_feishu_bot
    return load_feishu_bot(db, store, asset_id)


def write_requests(db: Database, store, settings: dict, conversation_id: str, account_id: int,
                   batch: dict, messages: list[dict]) -> int:
    """把这一批里识别出的商品写入求购表，返回写入的记录数。没有识别到商品时不写。"""
    if batch.get("has_products") is not True or batch.get("status") not in {"completed", "unchanged"}:
        return 0
    bot = load_bot(db, store, int(settings["skuTableAsset"]))
    # 表资产只保存最新地址，运行时按资产 ID 读取，避免资产改址后继续使用设置里的旧缓存
    from .assets_api import load_table_url
    base_token, table_id = resolve_table(bot, load_table_url(db, int(settings["skuTableId"])))
    table_ready(bot, base_token, table_id)
    # 求购表里的群 ID、查 uid 和算同步标识都用企微的真实会话 ID，和旧系统写入的记录保持一致
    wecom_conversation_id = wecom_id_of(db, conversation_id) or conversation_id
    group = wecom_conversation_id if wecom_conversation_id.startswith("R:") else "私聊"
    # 这批消息的到达时间按内部会话查：消息就记在这个账号的这条会话下
    rows = db.query_all(
        "SELECT send_time FROM messages WHERE conversation_id = ? AND message_id IN (%s)"
        % ",".join("?" for _ in messages),
        (conversation_id, *[item["message_id"] for item in messages]))
    received_ms = max(int(row["send_time"] or 0) for row in rows) * 1000
    date_is_text = is_date_text(bot, base_token, table_id)
    written = 0
    for index, mention in enumerate(batch.get("mentions") or []):
        identity = ["id", mention["id"]] if mention.get("id") else ["index", index]
        # 一个商品列出了多个可接受的容量时，每个容量单独一条记录
        for variant_index, (capacity, variant) in enumerate(_capacity_variants(mention)):
            extra = [] if not variant_index else [["capacity", capacity]]
            key = sync_key(account_id, wecom_conversation_id, batch["source_message_ids"], [*identity, *extra])
            fields = _mention_fields(variant, received_ms, group, key)
            if fields is None:
                continue
            if group != "私聊":
                fields["uid"] = group_uid(bot, base_token, group)
            if date_is_text:
                fields["日期"] = datetime.fromtimestamp(
                    fields["日期"] / 1000, timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
            fields = {name: value for name, value in fields.items() if value != ""}
            write_record(bot, base_token, table_id, fields)
            written += 1
    return written


def is_date_text(bot: FeishuBot, base_token: str, table_id: str) -> bool:
    """求购表的「日期」列是不是文本类型。

    是文本类型时写「2026-12-18」这样的文字；是日期类型时写毫秒时间戳，和旧系统一致。
    """
    for item in bot._pages(f"/bitable/v1/apps/{base_token}/tables/{table_id}/fields", {"page_size": "100"}):
        if item.get("field_name") == "日期":
            return item.get("type") == 1
    return False


def send_notification(db: Database, store, settings: dict, conversation_id: str, account_id: int,
                      batch: dict, messages: list[dict]) -> int:
    """往飞书通知群发一张卡片并 @ 设置里选的人。返回发送的消息数；没有配置通知群时不发。"""
    if not settings["skuNotifyChat"] or not int(settings["skuNotifyAsset"] or 0):
        return 0
    bot = load_bot(db, store, int(settings["skuNotifyAsset"]))
    at_open_ids = [item["openId"] for item in settings["skuNotifyMembers"] if item.get("openId")]
    card = notification_card(batch, messages, at_open_ids, workspace_link(db, account_id, conversation_id))
    bot.send_card(settings["skuNotifyChat"], card)
    return 1
