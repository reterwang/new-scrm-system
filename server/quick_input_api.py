"""快捷输入的接口：客服常用的一句话，可以带最多五张图片。

每条快捷输入属于一个分组或者一个账号。工作台显示的是「所属分组的 + 这个账号自己的」，
分组在前，账号自己的在后。这样同组账号共用一份常用话术，个别账号可以再加自己的。
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .assets_api import get_db

router = APIRouter(prefix="/api")

OWNER_TYPES = ("workspace", "account")
IMAGE_LIMIT = 5


class QuickInputBody(BaseModel):
    content: str = ""
    images: list[str] = []


def owner_exists(db, owner_type: str, owner_id: int) -> None:
    table = "workspaces" if owner_type == "workspace" else "accounts"
    if not db.query_one(f"SELECT 1 FROM {table} WHERE id = ?", (owner_id,)):
        raise HTTPException(404, "分组不存在" if owner_type == "workspace" else "账号不存在")


def item_view(row) -> dict[str, Any]:
    try:
        images = json.loads(row["images"] or "[]")
    except ValueError:
        images = []
    return {
        "id": row["id"],
        "ownerType": row["owner_type"],
        "ownerId": row["owner_id"],
        "content": row["content"] or "",
        # 图片文件名和访问地址都给出：发送时要传文件名，显示时用地址
        "images": images,
        "imageUrls": [f"/media/{name}" for name in images],
        # 这条是分组共用的，还是这个账号自己的
        "own": row["owner_type"] == "account",
    }


def validate(body: QuickInputBody) -> tuple[str, list[str]]:
    content = body.content.strip()
    images = [str(name) for name in body.images if str(name).strip()]
    if len(images) > IMAGE_LIMIT:
        raise HTTPException(400, f"一条快捷输入最多带 {IMAGE_LIMIT} 张图片")
    if not content and not images:
        raise HTTPException(400, "请填写文字或选择图片")
    return content, images


def load_items(db, owner_type: str, owner_id: int) -> list:
    return db.query_all(
        "SELECT * FROM quick_inputs WHERE owner_type = ? AND owner_id = ? ORDER BY sort_order, id",
        (owner_type, owner_id),
    )


@router.get("/accounts/{account_id}/quick-inputs/count")
def count_quick_inputs(account_id: int, request: Request):
    """这个账号自己的快捷输入数量，显示在账号页面的按钮上。"""
    db = get_db(request)
    row = db.query_one(
        "SELECT COUNT(*) AS n FROM quick_inputs WHERE owner_type = 'account' AND owner_id = ?", (account_id,))
    return {"count": int(row["n"]) if row else 0}


@router.get("/accounts/{account_id}/quick-inputs")
def account_quick_inputs(account_id: int, request: Request):
    """工作台用：一个账号的客服能看到的全部快捷输入，所属分组的在前，账号自己的在后。"""
    db = get_db(request)
    owner_exists(db, "account", account_id)
    workspace = db.query_one(
        "SELECT wa.workspace_id FROM workspace_accounts wa WHERE wa.account_id = ?", (account_id,))
    items = []
    if workspace:
        items.extend(load_items(db, "workspace", int(workspace["workspace_id"])))
    items.extend(load_items(db, "account", account_id))
    return {"items": [item_view(row) for row in items]}


@router.get("/quick-inputs/{owner_type}/{owner_id}")
def list_quick_inputs(owner_type: str, owner_id: int, request: Request):
    """某个分组或某个账号自己的快捷输入。"""
    if owner_type not in OWNER_TYPES:
        raise HTTPException(404, "所有者类型不存在")
    db = get_db(request)
    owner_exists(db, owner_type, owner_id)
    return {"items": [item_view(row) for row in load_items(db, owner_type, owner_id)]}


@router.post("/quick-inputs/{owner_type}/{owner_id}", status_code=201)
def create_quick_input(owner_type: str, owner_id: int, body: QuickInputBody, request: Request):
    if owner_type not in OWNER_TYPES:
        raise HTTPException(404, "所有者类型不存在")
    db = get_db(request)
    owner_exists(db, owner_type, owner_id)
    content, images = validate(body)
    # 新加的排在最后
    last = db.query_one(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 AS next FROM quick_inputs WHERE owner_type = ? AND owner_id = ?",
        (owner_type, owner_id),
    )
    item_id = db.execute(
        "INSERT INTO quick_inputs (owner_type, owner_id, content, images, sort_order) VALUES (?, ?, ?, ?, ?)",
        (owner_type, owner_id, content, json.dumps(images, ensure_ascii=False), int(last["next"])),
    )
    return item_view(db.query_one("SELECT * FROM quick_inputs WHERE id = ?", (item_id,)))


@router.put("/quick-inputs/{item_id}")
def update_quick_input(item_id: int, body: QuickInputBody, request: Request):
    db = get_db(request)
    if not db.query_one("SELECT 1 FROM quick_inputs WHERE id = ?", (item_id,)):
        raise HTTPException(404, "快捷输入不存在")
    content, images = validate(body)
    db.execute("UPDATE quick_inputs SET content = ?, images = ? WHERE id = ?",
               (content, json.dumps(images, ensure_ascii=False), item_id))
    return item_view(db.query_one("SELECT * FROM quick_inputs WHERE id = ?", (item_id,)))


@router.delete("/quick-inputs/{item_id}")
def delete_quick_input(item_id: int, request: Request):
    db = get_db(request)
    if not db.query_one("SELECT 1 FROM quick_inputs WHERE id = ?", (item_id,)):
        raise HTTPException(404, "快捷输入不存在")
    db.execute("DELETE FROM quick_inputs WHERE id = ?", (item_id,))
    return {"ok": True}


@router.post("/quick-inputs/{owner_type}/{owner_id}/reorder")
def reorder_quick_inputs(owner_type: str, owner_id: int, body: dict, request: Request):
    """按给定的顺序重新排列。body 的 ids 是这个所有者下全部快捷输入的 ID，按显示顺序排列。"""
    db = get_db(request)
    ids = [int(x) for x in (body.get("ids") or [])]
    rows = load_items(db, owner_type, owner_id)
    if sorted(ids) != sorted(int(row["id"]) for row in rows):
        raise HTTPException(400, "快捷输入的顺序和当前的内容不一致，请刷新后重试")
    for index, item_id in enumerate(ids):
        db.execute("UPDATE quick_inputs SET sort_order = ? WHERE id = ?", (index, item_id))
    return {"items": [item_view(row) for row in load_items(db, owner_type, owner_id)]}


def add_items(db, owner_type: str, owner_id: int, texts: list[str]) -> None:
    """为一个分组或账号批量添加文字快捷输入，按给出的顺序排列。"""
    for index, text in enumerate(texts):
        if str(text).strip():
            db.execute(
                "INSERT INTO quick_inputs (owner_type, owner_id, content, images, sort_order) VALUES (?, ?, ?, '[]', ?)",
                (owner_type, owner_id, str(text).strip(), index),
            )


def ensure_default_items(db, workspace_id: int) -> None:
    """一个分组还没有任何快捷输入时，给它加上默认的几条。"""
    from .settings import DEFAULT_QUICK_INPUTS

    if not db.query_one("SELECT 1 FROM quick_inputs WHERE owner_type = 'workspace' AND owner_id = ?", (workspace_id,)):
        add_items(db, "workspace", workspace_id, list(DEFAULT_QUICK_INPUTS))


def migrate_from_settings(db) -> None:
    """把分组设置里原来的文字快捷回复转成快捷输入的记录。

    以前快捷回复是分组设置里的一个文字数组，没有图片。每个分组只迁移一次：
    确认新记录已经写入后，才把它从设置里移除。以后快捷输入只存在 quick_inputs 表里。
    设置模板里的文字快捷回复同样不再需要，直接去掉。
    """
    for row in db.query_all("SELECT id, settings FROM workspaces"):
        try:
            settings = json.loads(row["settings"] or "{}")
        except ValueError:
            settings = {}
        texts = settings.get("quickReplies")
        if isinstance(texts, list) and texts:
            # 这个分组还没有任何快捷输入时才迁移，避免重复写入
            if not db.query_one("SELECT 1 FROM quick_inputs WHERE owner_type = 'workspace' AND owner_id = ?", (row["id"],)):
                add_items(db, "workspace", int(row["id"]), [str(text) for text in texts])
        if "quickReplies" in settings:
            settings.pop("quickReplies", None)
            db.execute("UPDATE workspaces SET settings = ? WHERE id = ?",
                       (json.dumps(settings, ensure_ascii=False), row["id"]))
    for row in db.query_all("SELECT id, settings FROM setting_templates"):
        try:
            settings = json.loads(row["settings"] or "{}")
        except ValueError:
            continue
        if "quickReplies" in settings:
            settings.pop("quickReplies", None)
            db.execute("UPDATE setting_templates SET settings = ? WHERE id = ?",
                       (json.dumps(settings, ensure_ascii=False), row["id"]))
