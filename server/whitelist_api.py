"""白名单的接口：所有分组共用的群名单，在管理中台的「白名单」页面管理。

每份白名单记录用哪个飞书机器人读哪张表的哪一列，以及最近一次读到的群 ID。
分组在自己的设置里选用其中一份。
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .assets_api import get_db, load_feishu_bot, load_table_url, secret_store
from .db import now_ts
from .feishu import FeishuError
from .whitelist import WhitelistError, load_group_ids, parse_table_url, sync_one

router = APIRouter(prefix="/api")


class WhitelistBody(BaseModel):
    name: str
    assetId: int
    # 选用的飞书表资产。旧页面可能只提交地址（tableUrl），两者至少有一个
    tableAssetId: int = 0
    tableUrl: str = ""
    columnName: str


def whitelist_view(row) -> dict[str, Any]:
    """一份白名单在页面上的内容。"""
    group_ids = json.loads(row["group_ids"] or "[]") if row["group_ids"] else []
    return {
        "id": row["id"],
        "name": row["name"],
        "assetId": row["asset_id"],
        "tableAssetId": row["table_asset_id"],
        "tableUrl": row["table_url"],
        "columnName": row["column_name"],
        "groupIds": group_ids,
        "count": len(group_ids),
        "syncedAt": row["synced_at"],
        "error": row["error"] or "",
    }


def get_whitelist(db, whitelist_id: int):
    row = db.query_one("SELECT * FROM whitelist_items WHERE id = ?", (whitelist_id,))
    if not row:
        raise HTTPException(404, "白名单不存在")
    return row


def clean_body(db, body: WhitelistBody, whitelist_id: int = 0) -> tuple[str, int, int, str, str]:
    """检查提交的内容，返回 (名称, 机器人 ID, 飞书表资产 ID, 表地址, 列名)。"""
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "请填写白名单名称")
    if db.query_one("SELECT 1 FROM whitelist_items WHERE name = ? AND id != ?", (name, whitelist_id)):
        raise HTTPException(409, "已经有同名的白名单")
    asset_id = int(body.assetId or 0)
    if not db.query_one("SELECT 1 FROM assets WHERE id = ? AND kind = 'feishu'", (asset_id,)):
        raise HTTPException(400, "请选择一个应用机器人")
    # 表地址来自选中的飞书表资产，不直接采用页面上填写的地址
    table_asset_id = int(body.tableAssetId or 0)
    if not table_asset_id:
        raise HTTPException(400, "请选择一张飞书表")
    try:
        table_url = load_table_url(db, table_asset_id)
    except LookupError as exc:
        raise HTTPException(400, f"{exc}，请重新选择") from exc
    column_name = body.columnName.strip()
    if not column_name:
        raise HTTPException(400, "请填写列名")
    return name, asset_id, table_asset_id, table_url, column_name


@router.get("/whitelists")
def list_whitelists(request: Request):
    db = get_db(request)
    rows = db.query_all("SELECT * FROM whitelist_items ORDER BY id")
    return {"items": [whitelist_view(row) for row in rows]}


@router.post("/whitelists", status_code=201)
def create_whitelist(body: WhitelistBody, request: Request):
    db = get_db(request)
    name, asset_id, table_asset_id, table_url, column_name = clean_body(db, body)
    whitelist_id = db.execute(
        "INSERT INTO whitelist_items (name, asset_id, table_url, table_asset_id, column_name, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (name, asset_id, table_url, table_asset_id, column_name, now_ts()),
    )
    # 新建后立即读取一次，页面上能马上看到结果
    sync_one(db, secret_store(request), whitelist_id)
    return whitelist_view(get_whitelist(db, whitelist_id))


@router.put("/whitelists/{whitelist_id}")
def update_whitelist(whitelist_id: int, body: WhitelistBody, request: Request):
    db = get_db(request)
    get_whitelist(db, whitelist_id)
    name, asset_id, table_asset_id, table_url, column_name = clean_body(db, body, whitelist_id)
    db.execute(
        "UPDATE whitelist_items SET name = ?, asset_id = ?, table_url = ?, table_asset_id = ?, column_name = ? WHERE id = ?",
        (name, asset_id, table_url, table_asset_id, column_name, whitelist_id),
    )
    sync_one(db, secret_store(request), whitelist_id)
    return whitelist_view(get_whitelist(db, whitelist_id))


@router.delete("/whitelists/{whitelist_id}")
def delete_whitelist(whitelist_id: int, request: Request):
    db = get_db(request)
    get_whitelist(db, whitelist_id)
    used_by = []
    for row in db.query_all("SELECT id, name, settings FROM workspaces"):
        settings = json.loads(row["settings"] or "{}")
        if int(settings.get("whitelistId") or 0) == whitelist_id:
            used_by.append(row["name"])
    if used_by:
        raise HTTPException(400, f"分组「{'」「'.join(used_by)}」正在使用这份白名单，请先在它们的设置里改选其他白名单")
    db.execute("DELETE FROM whitelist_items WHERE id = ?", (whitelist_id,))
    return {"ok": True}


@router.post("/whitelists/{whitelist_id}/sync")
def sync_whitelist(whitelist_id: int, request: Request):
    """立即读取一次这份白名单的飞书表。"""
    db = get_db(request)
    get_whitelist(db, whitelist_id)
    sync_one(db, secret_store(request), whitelist_id)
    return whitelist_view(get_whitelist(db, whitelist_id))


@router.get("/assets/{asset_id}/feishu/table-fields")
def feishu_table_fields(asset_id: int, request: Request, url: str = ""):
    """用这个机器人读出多维表里有哪些列，填白名单的列名时从这里选择。"""
    try:
        base_token, table_id = parse_table_url(url)
    except WhitelistError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        bot = load_feishu_bot(get_db(request), secret_store(request), asset_id)
        return {"items": bot.table_fields(base_token, table_id)}
    except LookupError as exc:
        raise HTTPException(400, str(exc)) from exc
    except FeishuError as exc:
        raise HTTPException(400, f"读取飞书表失败：{exc}") from exc


@router.get("/whitelists/{whitelist_id}")
def get_one_whitelist(whitelist_id: int, request: Request):
    db = get_db(request)
    return whitelist_view(get_whitelist(db, whitelist_id))


@router.get("/whitelists/{whitelist_id}/group-ids")
def whitelist_group_ids(whitelist_id: int, request: Request):
    """这份白名单当前的群 ID，供其他地方查询。"""
    db = get_db(request)
    get_whitelist(db, whitelist_id)
    return {"groupIds": load_group_ids(db, whitelist_id)}
