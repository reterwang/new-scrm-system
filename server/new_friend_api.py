"""分组的新好友成员解析与流程记录接口；清除记录不删除聊天。"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from . import new_friend_groups

router = APIRouter(prefix="/api/workspaces/{workspace_id}/new-friend")


def workspace_db(request: Request, workspace_id: int):
    db = request.app.state.db
    if not db.query_one("SELECT 1 FROM workspaces WHERE id = ?", (workspace_id,)):
        raise HTTPException(404, "分组不存在")
    return db


@router.get("/accounts/{account_id}/members")
def account_members(workspace_id: int, account_id: int, request: Request):
    db = workspace_db(request, workspace_id)
    account = db.query_one(
        "SELECT a.* FROM accounts a JOIN workspace_accounts wa ON wa.account_id = a.id "
        "WHERE wa.workspace_id = ? AND a.id = ?", (workspace_id, account_id))
    if not account:
        raise HTTPException(404, "账号不属于这个分组")
    try:
        return {"items": new_friend_groups.read_internal_contacts(dict(account))}
    except new_friend_groups.GroupNotReady as exc:
        raise HTTPException(502, str(exc)) from exc


@router.get("/accounts/{account_id}/members/resolve")
def resolve_account_member(workspace_id: int, account_id: int, request: Request,
                           userId: str = Query(..., min_length=1, max_length=256)):
    db = workspace_db(request, workspace_id)
    account = db.query_one(
        "SELECT a.* FROM accounts a JOIN workspace_accounts wa ON wa.account_id = a.id "
        "WHERE wa.workspace_id = ? AND a.id = ?", (workspace_id, account_id))
    if not account:
        raise HTTPException(404, "账号不属于这个分组")
    try:
        member = new_friend_groups.resolve_member(dict(account), userId)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except new_friend_groups.GroupNotReady as exc:
        raise HTTPException(502, str(exc)) from exc
    current = db.query_one(
        "SELECT a.* FROM accounts a JOIN workspace_accounts wa ON wa.account_id = a.id "
        "WHERE wa.workspace_id = ? AND a.id = ?", (workspace_id, account_id))
    if not current or any(current[key] != account[key] for key in ("user_id", "node_ip", "client_id", "http_port")):
        raise HTTPException(409, "账号接入位置或所属分组已变化，请重新解析昵称")
    return member


@router.get("/records")
def list_records(workspace_id: int, request: Request, limit: int = Query(20, ge=1, le=100),
                 offset: int = Query(0, ge=0)):
    from . import new_friend_flow

    db = workspace_db(request, workspace_id)
    return new_friend_flow.records(db, workspace_id, limit, offset)


@router.delete("/records/{session_key}")
def delete_record(workspace_id: int, session_key: str, request: Request, created_at: float = Query(...),
                 reviewed: bool = Query(False)):
    from . import new_friend_flow

    db = workspace_db(request, workspace_id)
    if not new_friend_flow.clear_record(db, workspace_id, session_key, created_at, reviewed=reviewed):
        listing = new_friend_flow.records(db, workspace_id, 100, 0)
        item = next((row for row in listing.get("items", [])
                     if row.get("session_key") == session_key and row.get("created_at") == created_at), None)
        if item and item.get("can_clear") and item.get("requires_review") and not reviewed:
            raise HTTPException(409, "结果待人工核对。请先核对实际消息、群及客户表记录，确认后清除此记录并解除防重")
        raise HTTPException(409, "记录已变化、仍在处理中或仍有未确认的外部操作，请刷新后核对")
    return {"ok": True}
