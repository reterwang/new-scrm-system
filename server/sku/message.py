"""Small, source-scoped product completion snapshots for notification cards."""
from __future__ import annotations

MAX_MENTIONS = 12
MAX_FIELDS = 24
_FAILURE_STATUSES = {"unavailable", "failed", "error", "timeout", "disabled", "pending", "generating"}
_EMPTY_OTHER_DESCRIPTIONS = {"缺", "缺失", "无", "暂无", "没有", "未提供", "未说明", "未填写", "空", "空白",
                             "未知", "不详", "未识别", "待确认", "unknown", "none", "null", "n/a", "-"}


def normalize_other_description(value: object) -> str:
    """Keep actual product requirements, using an empty string for missing values."""
    text = value.strip() if isinstance(value, str) else ""
    return "" if text.casefold() in _EMPTY_OTHER_DESCRIPTIONS else text


def _text(value: object, limit: int = 4000) -> str:
    return value[:limit] if isinstance(value, str) else ""


def _source_ids(values: object) -> list[str]:
    if not isinstance(values, list):
        return []
    return list(dict.fromkeys(value for value in values if isinstance(value, str) and value.strip()))


def build_product_completion_batch(result: dict, source_message_ids: list) -> dict | None:
    """Keep display fields only; source ownership comes exclusively from the caller."""
    if not isinstance(result, dict):
        return None
    unknown_failure = result.get("has_products") is None and result.get("status") in _FAILURE_STATUSES
    if ((result.get("has_products") is not True and not unknown_failure)
            or result.get("status") in {"no_product", "no_products"}
            or result.get("skip_reason") == "no_product"):
        return None
    batch = {key: _text(result.get(key), limit) for key, limit in (
        ("status", 60), ("original_text", 4000), ("normalized_text", 4000),
        ("reason", 500), ("catalog_version", 120),
    )}
    if isinstance(result.get("failure_stage"), str):
        batch["failure_stage"] = _text(result["failure_stage"], 60)
    completion_id = result.get("completion_id")
    if (isinstance(completion_id, str) and len(completion_id) == 32
            and all(char in "0123456789abcdef" for char in completion_id)):
        batch["completion_id"] = completion_id
    batch["has_products"] = result.get("has_products") if isinstance(result.get("has_products"), bool) else None
    batch["source_message_ids"] = _source_ids(source_message_ids)
    batch["mentions"] = []
    mentions = result.get("mentions")
    for item in mentions[:MAX_MENTIONS] if isinstance(mentions, list) else []:
        if not isinstance(item, dict):
            continue
        mention = {key: _text(item[key], 500) for key in (
            "id", "text", "brand", "model", "category", "other_description", "status", "reason", "normalized_text",
        ) if isinstance(item.get(key), str)}
        fields = item.get("fields")
        if isinstance(fields, list):
            mention["fields"] = [
                {key: _text(field[key], 500) for key in ("name", "value", "status", "reason", "polarity")
                 if isinstance(field.get(key), str)}
                for field in fields[:MAX_FIELDS] if isinstance(field, dict)
            ]
        batch["mentions"].append(mention)
    return batch


def merge_product_completion_batches(*groups: list) -> list:
    """Replace an exact source batch in place without adding later source messages."""
    batches = []
    positions = {}
    for group in groups:
        for item in group if isinstance(group, list) else []:
            if not isinstance(item, dict):
                continue
            batch = build_product_completion_batch(item, item.get("source_message_ids", []))
            if batch is None:
                continue
            key = frozenset(batch["source_message_ids"])
            if key in positions:
                index = positions[key]
                batch["source_message_ids"] = batches[index]["source_message_ids"]
                batches[index] = batch
            else:
                positions[key] = len(batches)
                batches.append(batch)
    return batches[-MAX_MENTIONS:]


def _product_result(mention: dict) -> str:
    normalized = _text(mention.get("normalized_text"), 1200).strip()
    if normalized:
        return normalized
    fields = mention.get("fields") or []
    fields = [item for item in fields if isinstance(item, dict) and isinstance(item.get("value"), str)]
    model = next((item["value"] for item in fields if item.get("name") == "型号名称"), "")
    brand = _text(mention.get("brand"), 120).strip()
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


def _product_failure(reason: str) -> str:
    if "连接失败或超时" in reason:
        return "补全服务连接失败或超时，请人工核对"
    if "超时" in reason or "总耗时" in reason:
        return "补全超时，请人工核对"
    if "连接失败" in reason:
        return "补全服务连接失败，请人工核对"
    if "完整文本" in reason or "响应" in reason:
        return "补全结果不完整，请人工核对"
    return "暂未完成，请人工核对"


def product_completion_elements(batches: list, *, message_ids: list | None = None) -> list[dict]:
    """Render product-only source/result pairs using Feishu's native table."""
    rows = []
    notices = []
    snapshots = merge_product_completion_batches(batches)
    for batch in snapshots:
        if batch["has_products"] is None and batch["status"] in _FAILURE_STATUSES:
            failure = "本批商品识别未完成，不能判断是否有商品；" + _product_failure(batch["reason"])
            if failure not in notices:
                notices.append(failure)
            continue
        for mention in batch["mentions"]:
            source = _text(mention.get("text"), 1000).strip()
            if not source:
                continue
            normalized = _product_failure(batch["reason"]) if batch["status"] in _FAILURE_STATUSES else _product_result(mention)
            rows.append({"original_description": source, "normalized_text": normalized})
            if len(rows) >= MAX_MENTIONS:
                break
        if len(rows) >= MAX_MENTIONS:
            break
    if snapshots and message_ids:
        covered = {value for batch in snapshots for value in batch["source_message_ids"]}
        unprocessed = set(_source_ids(message_ids)) - covered
        if unprocessed:
            notices.append("部分合并消息尚无对应的产品识别结果；上表仅对应已处理批次，请人工核对后续消息。")
    if not rows and not notices:
        return []
    elements = [{"tag": "markdown", "content": "**产品识别与补全**"}]
    if rows:
        elements.append({"tag": "table", "columns": [
            {"name": "original_description", "display_name": "原文描述", "data_type": "text"},
            {"name": "normalized_text", "display_name": "产品补全结果", "data_type": "text"},
        ], "rows": rows})
    elements.extend({"tag": "markdown", "content": notice} for notice in notices)
    return elements
