"""白名单：从飞书表读出一列群 ID，去重后作为一份群名单。

白名单是所有分组共用的，可以有多个，各自记录用哪个飞书机器人读哪张表的哪一列。
分组在设置里选用其中一份；各功能通过自己的「作用范围」决定是否只对名单内的群生效。
白名单不决定哪些群被接待，私聊也不受它影响。

读取在后台定时进行。读取失败时保留上一次的名单，并把失败原因记下来。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any

from .db import Database, now_ts
from .runtime_paths import active_task, active_work

logger = logging.getLogger("qimu.whitelist")

SYNC_INTERVAL_SECONDS = 60
# 多维表地址：https://xxx.feishu.cn/base/<文档标识>?table=<数据表标识>
#            https://xxx.feishu.cn/wiki/<文档标识>?table=<数据表标识>
DOCUMENT_RE = re.compile(r"feishu\.cn/(?:base|wiki)/([A-Za-z0-9]+)")
TABLE_RE = re.compile(r"[?&]table=([A-Za-z0-9]+)")


class WhitelistError(Exception):
    """白名单配置不完整或读取失败，提示会直接显示在设置页上。"""


def parse_table_url(url: str) -> tuple[str, str]:
    """从多维表地址里取出文档标识和数据表标识。"""
    document = DOCUMENT_RE.search(url)
    table = TABLE_RE.search(url)
    if not document or not table:
        raise WhitelistError("表地址不完整，请粘贴形如 https://xxx.feishu.cn/base/xxxx?table=tblxxxx 的地址")
    return document.group(1), table.group(1)


def cell_text(value: Any) -> str:
    """多维表的单元格可能是文字、数字，或者带链接的文字对象，这里统一转成文字。"""
    if isinstance(value, list):
        return ",".join(cell_text(item) for item in value)
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or value.get("id") or "").strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value).strip()


def unique(values: list[str]) -> list[str]:
    """去掉空白项和重复项，保留第一次出现的顺序。"""
    return list(dict.fromkeys(value.strip() for value in values if value.strip()))


def read_column(records: list[dict[str, Any]], column: str) -> list[str]:
    """取出每一行在这一列的值并去重。一个单元格里用逗号分开的多个值分别算作一项。"""
    values: list[str] = []
    for record in records:
        fields = record.get("fields")
        if isinstance(fields, dict):
            values.extend(cell_text(fields.get(column)).replace("，", ",").split(","))
    return unique(values)


def load_group_ids(db: Database, whitelist_id: int) -> list[str]:
    """一份白名单当前读到的群 ID。还没有读取过时为空。"""
    row = db.query_one("SELECT group_ids FROM whitelist_items WHERE id = ?", (whitelist_id,))
    if not row or not row["group_ids"]:
        return []
    try:
        values = json.loads(row["group_ids"])
    except ValueError:
        return []
    return [str(value) for value in values]


@active_task
def sync_one(db: Database, store, whitelist_id: int) -> dict[str, Any] | None:
    """读取一份白名单的飞书表并更新名单，以表的内容为准。

    失败时不改动现有名单，只记录原因。
    """
    from .assets_api import load_feishu_bot, load_table_url

    row = db.query_one("SELECT * FROM whitelist_items WHERE id = ?", (whitelist_id,))
    if not row:
        return {"status": "missing"}
    try:
        table_url = load_table_url(db, int(row["table_asset_id"])) if int(row["table_asset_id"] or 0) else row["table_url"]
        base_token, table_id = parse_table_url(table_url)
        bot = load_feishu_bot(db, store, int(row["asset_id"]))
        try:
            records = bot.table_records(base_token, table_id)
        except Exception as exc:
            raise WhitelistError(f"读取飞书表失败：{exc}") from exc
        group_ids = read_column(records, row["column_name"])
    except (WhitelistError, LookupError) as exc:
        # 只记录失败原因，已有的名单保持不变
        db.execute("UPDATE whitelist_items SET error = ? WHERE id = ?", (str(exc)[:500], whitelist_id))
        logger.warning("白名单读取失败 id=%s: %s", whitelist_id, exc)
        return {"status": "failed", "error": str(exc)}

    db.execute(
        "UPDATE whitelist_items SET group_ids = ?, synced_at = ?, error = '' WHERE id = ?",
        (json.dumps(group_ids, ensure_ascii=False), now_ts(), whitelist_id),
    )
    logger.info("白名单已更新 id=%s 群数=%d", whitelist_id, len(group_ids))
    return {"status": "success", "count": len(group_ids)}


def sync_all(db: Database, store) -> None:
    """读取所有白名单。"""
    with active_work() as admitted:
        if not admitted:
            return
        rows = db.query_all("SELECT id FROM whitelist_items")
    for row in rows:
        try:
            sync_one(db, store, int(row["id"]))
        except Exception as exc:
            logger.warning("白名单读取出错 id=%s: %s", row["id"], exc)


def start(db: Database, store) -> None:
    """启动后台读取：服务启动时读一次，之后每隔一分钟读一次。"""
    def run() -> None:
        while True:
            try:
                sync_all(db, store)
            except Exception as exc:
                logger.warning("白名单读取任务出错：%s", exc)
            time.sleep(SYNC_INTERVAL_SECONDS)

    thread = threading.Thread(target=run, daemon=True, name="whitelist-sync")
    thread.start()
