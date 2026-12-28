"""资产、分组设置、设置模板的接口。

资产是所有分组共用的外部服务（模型服务、飞书机器人）。
这是内网系统，查询时直接返回密钥，页面上默认显示为圆点，点击后显示明文。
"""
from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from .ai_runtime import DEFAULT_RUNTIME_URL
from .feishu import FeishuBot, FeishuError, parse_bitable_url

from .db import Database, now_ts
from .secrets import SecretStore
from .settings import TABLE_REFS, clean_settings, load_settings, new_friend_greeting_error, scope_error
from .whitelist import WhitelistError, parse_table_url

router = APIRouter(prefix="/api")

# 各类资产各自的非密钥字段
ASSET_FIELDS = {
    # AI 服务只需要地址和密钥；具体用哪个模型、什么参数，由使用它的功能自己决定
    "ai": [("baseUrl", "服务地址")],
    "feishu": [("appId", "应用 ID")],
    # 飞书表只保存一张多维表的地址，不绑定机器人：用哪个机器人读写由各功能自己选择
    "table": [("url", "表地址")],
}
ASSET_LABELS = {"ai": "AI 服务", "feishu": "飞书机器人", "table": "飞书表"}
ASSET_KINDS = ("ai", "feishu", "table")
# 没有密钥的资产类型
NO_SECRET_KINDS = ("table",)


def get_db(request: Request):
    return request.app.state.db


def secret_store(request: Request) -> SecretStore:
    return request.app.state.secrets


def asset_config(kind: str, config: dict[str, Any]) -> dict[str, str]:
    """只保留这类资产认识的字段。"""
    return {key: str(config.get(key) or "").strip() for key, _ in ASSET_FIELDS[kind]}


def check_asset_fields(kind: str, config: dict[str, str], secret: str, current_secret: str = "") -> None:
    """资产保存后要能直接使用，所以名称以外的必填项也检查一遍。"""
    for key, label in ASSET_FIELDS[kind]:
        if not config.get(key):
            raise HTTPException(400, f"请填写{label}")
    if kind in NO_SECRET_KINDS:
        return
    if not (secret or current_secret):
        raise HTTPException(400, "请填写密钥")


def check_table_url(kind: str, config: dict[str, str]) -> None:
    """飞书表的地址必须是带 table 参数的多维表地址，和各功能运行时解析的方式一致。"""
    if kind != "table":
        return
    try:
        parse_table_url(config["url"])
    except WhitelistError as exc:
        raise HTTPException(400, str(exc)) from exc


def table_used_by(db, asset_id: int) -> list[str]:
    """这张飞书表正在被哪些地方使用：分组的设置、设置模板、白名单。返回这些地方的名称。"""
    used: list[str] = []
    for row in db.query_all("SELECT id, name, settings FROM workspaces"):
        settings = clean_settings(_load_json(row["settings"]))
        labels = [label for _, table_key, _, label in TABLE_REFS if settings[table_key] == asset_id]
        if labels:
            used.append(f"分组「{row['name']}」的「{'」「'.join(labels)}」")
    for row in db.query_all("SELECT name, settings FROM setting_templates"):
        settings = clean_settings(_load_json(row["settings"]))
        if any(settings[table_key] == asset_id for _, table_key, _, _ in TABLE_REFS):
            used.append(f"设置模板「{row['name']}」")
    for row in db.query_all("SELECT name FROM whitelist_items WHERE table_asset_id = ?", (asset_id,)):
        used.append(f"白名单「{row['name']}」")
    return used


def feishu_bot_used_by(db, asset_id: int) -> list[str]:
    """保护新好友和采用率日报引用的机器人，覆盖分组和模板，不按功能开关过滤。"""
    used: list[str] = []
    for table, label in (("workspaces", "分组"), ("setting_templates", "设置模板")):
        for row in db.query_all(f"SELECT name, settings FROM {table}"):
            settings = clean_settings(_load_json(row["settings"]))
            if any(settings[key] == asset_id for key in ("newFriendTableBot", "newFriendResultBot")):
                used.append(f"{label}「{row['name']}」的新好友")
            if settings["aiUsageReportBot"] == asset_id:
                used.append(f"{label}「{row['name']}」的采用率日报")
    return used


def _load_json(text: str | None) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


class AssetCreate(BaseModel):
    kind: str
    name: str
    config: dict[str, Any] = {}
    secret: str = ""


class AssetUpdate(BaseModel):
    name: str | None = None
    config: dict[str, Any] | None = None
    # 不提交表示不修改；提交空字符串表示删除
    secret: str | None = None


class WorkspaceSettingsUpdate(BaseModel):
    settings: dict[str, Any]


class TemplateCreate(BaseModel):
    name: str
    settings: dict[str, Any]


def asset_view(row, store: SecretStore) -> dict[str, Any]:
    config = json.loads(row["config"] or "{}")
    return {
        "id": row["id"], "kind": row["kind"], "name": row["name"],
        "config": asset_config(row["kind"], config),
        "secret": store.get(f"asset:{row['id']}"),
    }


@router.get("/assets")
def list_assets(request: Request):
    db = get_db(request)
    store = secret_store(request)
    return {"items": [asset_view(row, store) for row in db.query_all(
        "SELECT id, kind, name, config FROM assets ORDER BY kind, id")]}


@router.post("/assets", status_code=201)
def create_asset(body: AssetCreate, request: Request):
    if body.kind not in ASSET_KINDS:
        raise HTTPException(400, "未知的资产类型")
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "请填写资产名称")
    db = get_db(request)
    if db.query_one("SELECT 1 FROM assets WHERE kind = ? AND name = ?", (body.kind, name)):
        raise HTTPException(409, "同一类型下已经有同名的资产")
    config = asset_config(body.kind, body.config)
    check_asset_fields(body.kind, config, body.secret.strip())
    check_table_url(body.kind, config)
    asset_id = db.execute(
        "INSERT INTO assets (kind, name, config, created_at) VALUES (?, ?, ?, ?)",
        (body.kind, name, json.dumps(config, ensure_ascii=False), now_ts()),
    )
    if body.secret:
        secret_store(request).set(f"asset:{asset_id}", body.secret.strip())
    row = db.query_one("SELECT id, kind, name, config FROM assets WHERE id = ?", (asset_id,))
    return asset_view(row, secret_store(request))


@router.put("/assets/{asset_id}")
def update_asset(asset_id: int, body: AssetUpdate, request: Request):
    db = get_db(request)
    row = db.query_one("SELECT id, kind, name, config FROM assets WHERE id = ?", (asset_id,))
    if not row:
        raise HTTPException(404, "资产不存在")
    if body.name is not None:
        name = body.name.strip()
        if not name:
            raise HTTPException(400, "请填写资产名称")
        db.execute("UPDATE assets SET name = ? WHERE id = ?", (name, asset_id))
    if body.config is not None:
        config = asset_config(row["kind"], body.config)
        check_asset_fields(row["kind"], config, body.secret.strip() if body.secret is not None else "", secret_store(request).get(f"asset:{asset_id}"))
        check_table_url(row["kind"], config)
        db.execute("UPDATE assets SET config = ? WHERE id = ?",
                   (json.dumps(config, ensure_ascii=False), asset_id))
    elif body.secret == "":
        # 只清空密钥时，资产会变得不可用
        raise HTTPException(400, "请填写密钥")
    if body.secret is not None:
        secret_store(request).set(f"asset:{asset_id}", body.secret.strip())
    row = db.query_one("SELECT id, kind, name, config FROM assets WHERE id = ?", (asset_id,))
    return asset_view(row, secret_store(request))


@router.delete("/assets/{asset_id}")
def delete_asset(asset_id: int, request: Request):
    db = get_db(request)
    asset = db.query_one("SELECT kind FROM assets WHERE id = ?", (asset_id,))
    if not asset:
        raise HTTPException(404, "资产不存在")
    if asset["kind"] == "feishu" and (used_by := feishu_bot_used_by(db, asset_id)):
        raise HTTPException(400, f"这个机器人正在被{'、'.join(used_by)}使用，请先在那些地方改选其他机器人")
    used_by = table_used_by(db, asset_id)
    if used_by:
        raise HTTPException(400, f"这张飞书表正在被{'、'.join(used_by)}使用，请先在那些地方改选其他飞书表")
    db.execute("DELETE FROM assets WHERE id = ?", (asset_id,))
    secret_store(request).remove(f"asset:{asset_id}")
    return {"ok": True}


def load_table_url(db, asset_id: int) -> str:
    """按资产 ID 取出一个飞书表的地址。"""
    row = db.query_one("SELECT config FROM assets WHERE id = ? AND kind = 'table'", (asset_id,))
    if not row:
        raise LookupError("飞书表不存在")
    url = asset_config("table", _load_json(row["config"]))["url"]
    if not url:
        raise LookupError("这个飞书表还没有填写表地址")
    return url


def load_feishu_bot(db, store: SecretStore, asset_id: int) -> FeishuBot:
    """按资产 ID 取出一个飞书机器人。后台任务也用它，所以不依赖请求对象。"""
    row = db.query_one("SELECT id, kind, config FROM assets WHERE id = ? AND kind = 'feishu'", (asset_id,))
    if not row:
        raise LookupError("飞书机器人不存在")
    config = json.loads(row["config"] or "{}")
    secret = store.get(f"asset:{asset_id}")
    if not config.get("appId") or not secret:
        raise LookupError("这个飞书机器人还没有填写应用 ID 或密钥")
    return FeishuBot(config["appId"], secret)


def load_ai_asset(db, store: SecretStore, asset_id: int) -> tuple[str, str]:
    """按资产 ID 取出一个 AI 服务的地址和密钥。后台任务也用它，所以不依赖请求对象。"""
    row = db.query_one("SELECT id, kind, config FROM assets WHERE id = ? AND kind = 'ai'", (asset_id,))
    if not row:
        raise LookupError("AI 服务不存在")
    config = json.loads(row["config"] or "{}")
    secret = store.get(f"asset:{asset_id}")
    if not config.get("baseUrl") or not secret:
        raise LookupError("这个 AI 服务还没有填写服务地址或密钥")
    return config["baseUrl"], secret


def feishu_bot_of(asset_id: int, request: Request) -> FeishuBot:
    try:
        return load_feishu_bot(get_db(request), secret_store(request), asset_id)
    except LookupError as exc:
        raise HTTPException(404 if "不存在" in str(exc) else 400, str(exc)) from exc


@router.get("/assets/{asset_id}/feishu/groups")
def feishu_groups(asset_id: int, request: Request):
    """机器人所在的飞书群。"""
    try:
        return {"items": feishu_bot_of(asset_id, request).groups()}
    except FeishuError as exc:
        raise HTTPException(502, str(exc)) from exc


@router.get("/assets/{asset_id}/feishu/members")
def feishu_members(asset_id: int, request: Request, chatId: str = ""):
    """一个飞书群里的成员。"""
    if not chatId.startswith("oc_"):
        raise HTTPException(400, "请先选择通知群")
    try:
        return {"items": feishu_bot_of(asset_id, request).members(chatId)}
    except FeishuError as exc:
        raise HTTPException(502, str(exc)) from exc


class GeneralSettingsUpdate(BaseModel):
    runtimeUrl: str = ""


def load_general(db) -> dict:
    """通用设置：与分组无关的全局配置。"""
    row = db.query_one("SELECT value FROM general_settings WHERE key = 'runtimeUrl'")
    return {"runtimeUrl": row["value"] if row else DEFAULT_RUNTIME_URL}


@router.get("/general-settings")
def get_general_settings(request: Request):
    return load_general(get_db(request))


@router.put("/general-settings")
def update_general_settings(body: GeneralSettingsUpdate, request: Request):
    url = body.runtimeUrl.strip().rstrip("/")
    db = get_db(request)
    db.execute("INSERT INTO general_settings (key, value, updated_at) VALUES ('runtimeUrl', ?, ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
               (url, now_ts()))
    return load_general(db)


@router.get("/workspaces/{workspace_id}/settings")
def get_workspace_settings(workspace_id: int, request: Request):
    db = get_db(request)
    if not db.query_one("SELECT 1 FROM workspaces WHERE id = ?", (workspace_id,)):
        raise HTTPException(404, "分组不存在")
    return load_settings(db, workspace_id)


def check_new_friend_result_target(db, settings: dict[str, Any]) -> None:
    """结果提醒可不配置；开启新好友后，选用了提醒就必须选齐机器人和群。"""
    if not settings["settingNewFriend"]:
        return
    bot_id, chat_id = settings["newFriendResultBot"], settings["newFriendResultChat"]
    if not bot_id and not chat_id:
        return
    if not db.query_one("SELECT 1 FROM assets WHERE id = ? AND kind = 'feishu'", (bot_id,)):
        raise HTTPException(400, "「新好友」流程结果提醒需要选择一个应用机器人资产，请重新选择")
    if not chat_id:
        raise HTTPException(400, "「新好友」流程结果提醒需要选择飞书群")


def check_ai_usage_report_target(db, settings: dict[str, Any]) -> None:
    """AI 建议回复开启后才启用日报；只检查本地资产及格式。"""
    if not settings["settingAi"] or not settings["settingAiUsageReport"]:
        return
    if not settings["aiUsageReportAccounts"]:
        raise HTTPException(400, "「采用率日报」需要至少勾选一个账号参与每日定时推送")
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", settings["aiUsageReportTime"]):
        raise HTTPException(400, "「采用率日报」发送时间需要使用合法的 HH:mm 格式（北京时间）")
    asset = db.query_one("SELECT config FROM assets WHERE id = ? AND kind = 'feishu'", (settings["aiUsageReportBot"],))
    if not asset or not asset_config("feishu", _load_json(asset["config"]))["appId"]:
        raise HTTPException(400, "「采用率日报」需要选择已填写应用 ID 的应用机器人资产，请重新选择")
    if not re.fullmatch(r"oc_\S+", settings["aiUsageReportChat"]):
        raise HTTPException(400, "「采用率日报」需要从机器人所在的飞书群中选择通知群")


@router.put("/workspaces/{workspace_id}/settings")
def update_workspace_settings(workspace_id: int, body: WorkspaceSettingsUpdate, request: Request):
    """保存一个分组的设置。打开某个功能时，它选用的资产必须存在。"""
    db = get_db(request)
    if not db.query_one("SELECT 1 FROM workspaces WHERE id = ?", (workspace_id,)):
        raise HTTPException(404, "分组不存在")
    settings = clean_settings(body.settings)
    if problem := new_friend_greeting_error(settings):
        raise HTTPException(400, problem)
    check_new_friend_result_target(db, settings)
    accounts = db.query_all(
        "SELECT a.id, a.user_id, a.username FROM accounts a JOIN workspace_accounts wa ON wa.account_id = a.id "
        "WHERE wa.workspace_id = ? ORDER BY a.id", (workspace_id,))
    account_ids = {str(row["id"]) for row in accounts}
    # 跨分组载入模板、或页面打开期间账号被移组时，不能带回其他分组的成员选择
    settings["newFriendMembers"] = {key: value for key, value in settings["newFriendMembers"].items() if key in account_ids}
    settings["aiUsageReportAccounts"] = [account_id for account_id in settings["aiUsageReportAccounts"] if str(account_id) in account_ids]
    # 先限定本组账号再校验；模板保存不按目标分组过滤，应用到分组时才过滤
    check_ai_usage_report_target(db, settings)
    # (功能开关, 选择的资产, 这类功能需要的资产类型, 功能名称)
    needs = [
        ("settingSku", "skuAsset", "ai", "SKU 补全"),
        ("settingNotify", "notifyAsset", "feishu", "消息群提醒"),
        ("settingNewFriend", "newFriendAsset", "ai", "新好友"),
    ]
    for switch, asset_key, kind, label in needs:
        if not settings[switch]:
            continue
        asset_id = int(settings[asset_key] or 0)
        asset = db.query_one("SELECT 1 FROM assets WHERE id = ? AND kind = ?", (asset_id, kind)) if asset_id else None
        if not asset:
            raise HTTPException(400, f"「{label}」需要先选择一个{ASSET_LABELS[kind]}资产")
    # SKU 补全要写入求购表，所以还要选一个读写表的机器人并填写求购表地址
    if settings["settingSku"]:
        if not settings["skuTableAsset"]:
            raise HTTPException(400, "「SKU 补全」需要选择读写求购表使用的机器人")
        if not db.query_one("SELECT 1 FROM assets WHERE id = ? AND kind = 'feishu'", (settings["skuTableAsset"],)):
            raise HTTPException(400, "「SKU 补全」读写求购表使用的机器人不存在，请重新选择")
        if settings["skuNotifyChat"] and not db.query_one(
                "SELECT 1 FROM assets WHERE id = ? AND kind = 'feishu'", (settings["skuNotifyAsset"],)):
            raise HTTPException(400, "「SKU 补全」选择了通知群，还需要选择发通知使用的机器人")
    if settings["settingNewFriend"]:
        if not accounts:
            raise HTTPException(400, "「新好友」需要先为这个分组分配企微账号")
        for account in accounts:
            selected = settings["newFriendMembers"].get(str(account["id"]), [])
            name = account["username"] or f"账号 {account['id']}"
            if not selected or not any(item["userId"] != str(account["user_id"] or "") for item in selected):
                raise HTTPException(400, f"「新好友」需要为「{name}」填写并解析至少一位该账号之外的固定成员 ID")
            if len(selected) > 30:
                raise HTTPException(400, f"「新好友」账号「{name}」的固定成员最多选择30人")
    # 进群指引：打开后要有欢迎语关键词、进群关键词和两张图片
    if settings["settingJoinGuide"]:
        if not settings["joinGuideWelcomeKeyword"]:
            raise HTTPException(400, "「进群指引」需要填写欢迎语关键词")
        if not settings["joinGuideKeywords"]:
            raise HTTPException(400, "「进群指引」需要填写至少一个进群关键词")
        if len(settings["joinGuideImages"]) != 2:
            raise HTTPException(400, "「进群指引」需要上传两张图片")
    # 消息群提醒：打开后要选通知群；勾了「@ 固定成员」就要选至少一位成员
    if settings["settingNotify"]:
        if not settings["notifyChat"]:
            raise HTTPException(400, "「消息群提醒」需要选择通知群")
        if settings["notifyAtMembers"] and not settings["notifyMembers"]:
            raise HTTPException(400, "「消息群提醒」勾选了「@ 固定成员」，需要选择至少一位成员")
    # 用到飞书表的功能：功能打开时必须选中一张飞书表资产，按它把表地址填回地址键。
    # 读取和发送进度只认地址键，所以换表后同步标识和发送进度完全不受影响
    for switch, table_key, url_key, label in TABLE_REFS:
        if not settings[switch]:
            continue
        if not settings[table_key]:
            raise HTTPException(400, f"「{label}」需要选择一张飞书表")
        try:
            settings[url_key] = load_table_url(db, settings[table_key])
        except LookupError as exc:
            raise HTTPException(400, f"「{label}」{exc}，请重新选择") from exc
    if settings["settingNewFriend"]:
        from .new_friend_sync import BASE_TOKEN, TABLE_ID

        try:
            kind, document, table_id = parse_bitable_url(settings["newFriendTableUrl"])
        except FeishuError as exc:
            raise HTTPException(400, "「新好友」客户表地址无效，请重新选择原客户表") from exc
        if table_id != TABLE_ID or (kind == "base" and document != BASE_TOKEN):
            raise HTTPException(400, "「新好友」需要使用原来的同一张客户表，请重新选择正确的飞书表资产")
        # wiki 地址的实际 Base 需要联网解析，由同步 worker 在任何写入前核对
    # 读表发消息和新好友：需要读写表的机器人
    for switch, bot_key, label in (
            ("settingTableSendFree", "tableSendFreeBot", "自由市场读表发消息"),
            ("settingTableSendService", "tableSendServiceBot", "客服读表发消息"),
            ("settingNewFriend", "newFriendTableBot", "新好友")):
        if not settings[switch]:
            continue
        if not db.query_one("SELECT 1 FROM assets WHERE id = ? AND kind = 'feishu'", (settings[bot_key],)):
            raise HTTPException(400, f"「{label}」需要选择读写表使用的机器人")
    # 各功能的作用范围：开启的功能至少选一项；用到「白名单的群聊」时必须为这个分组选用一份白名单
    if problem := scope_error(settings):
        raise HTTPException(400, problem)
    if settings["whitelistId"] and not db.query_one("SELECT 1 FROM whitelist_items WHERE id = ?", (settings["whitelistId"],)):
        raise HTTPException(400, "选用的白名单不存在，请重新选择")
    from .ai_usage_report import sync_schedule
    with db.transaction():
        db.execute("UPDATE workspaces SET settings = ? WHERE id = ?",
                   (json.dumps(settings, ensure_ascii=False), workspace_id))
        sync_schedule(db, workspace_id)
    return settings


def import_table_assets(db) -> None:
    """把原来手填的表地址登记成飞书表资产。服务启动时调用，可以重复执行。

    以前分组设置和白名单里直接填表地址。这里为每个还没有登记的地址建一个飞书表资产
    （名称用地址里的文档标识，不调用飞书接口），并让各处改为选中它。
    同一个地址只登记一次；原来选的机器人不动，地址键的值也不变。
    """
    from .whitelist import DOCUMENT_RE, TABLE_RE

    existing = {asset_config("table", _load_json(row["config"]))["url"]: int(row["id"])
                for row in db.query_all("SELECT id, config FROM assets WHERE kind = 'table'")}

    def table_id_for(url: str) -> int:
        url = url.strip()
        if url not in existing:
            document = DOCUMENT_RE.search(url)
            # 名称用地址里的文档标识。同一个文档里的不同数据表标识相同，后面补上数据表标识区分
            base = document.group(1) if document else "导入的表"
            name = base
            if db.query_one("SELECT 1 FROM assets WHERE kind = 'table' AND name = ?", (name,)):
                table = TABLE_RE.search(url)
                name = f"{base}（{table.group(1)}）" if table else f"{base}（{len(existing) + 1}）"
            asset_id = db.execute(
                "INSERT INTO assets (kind, name, config, created_at) VALUES ('table', ?, ?, ?)",
                (name, json.dumps({"url": url}, ensure_ascii=False), now_ts()))
            existing[url] = asset_id
        return existing[url]

    for row in db.query_all("SELECT id, name, settings FROM workspaces"):
        settings = clean_settings(_load_json(row["settings"]))
        changed = False
        for _, table_key, url_key, _ in TABLE_REFS:
            if settings[url_key] and not settings[table_key]:
                settings[table_key] = table_id_for(settings[url_key])
                changed = True
        if changed:
            db.execute("UPDATE workspaces SET settings = ? WHERE id = ?",
                       (json.dumps(settings, ensure_ascii=False), row["id"]))
    for row in db.query_all("SELECT id, settings FROM setting_templates"):
        settings = clean_settings(_load_json(row["settings"]))
        changed = False
        for _, table_key, url_key, _ in TABLE_REFS:
            if settings[url_key] and not settings[table_key]:
                settings[table_key] = table_id_for(settings[url_key])
                changed = True
        if changed:
            db.execute("UPDATE setting_templates SET settings = ? WHERE id = ?",
                       (json.dumps(settings, ensure_ascii=False), row["id"]))
    for row in db.query_all("SELECT id, table_url FROM whitelist_items WHERE table_asset_id = 0"):
        table_id = table_id_for(row["table_url"])
        db.execute("UPDATE whitelist_items SET table_asset_id = ? WHERE id = ?", (table_id, row["id"]))


@router.get("/setting-templates")
def list_templates(request: Request):
    db = get_db(request)
    rows = db.query_all("SELECT id, name, settings, created_at FROM setting_templates ORDER BY id")
    return {"items": [{"id": row["id"], "name": row["name"],
                       "settings": clean_settings(json.loads(row["settings"]))} for row in rows]}


@router.post("/setting-templates", status_code=201)
def create_template(body: TemplateCreate, request: Request):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "请填写模板名称")
    settings = clean_settings(body.settings)
    if problem := new_friend_greeting_error(settings):
        raise HTTPException(400, problem)
    db = get_db(request)
    check_new_friend_result_target(db, settings)
    check_ai_usage_report_target(db, settings)
    # 同名模板直接覆盖，方便反复保存
    settings = json.dumps(settings, ensure_ascii=False)
    if db.query_one("SELECT 1 FROM setting_templates WHERE name = ?", (name,)):
        db.execute("UPDATE setting_templates SET settings = ? WHERE name = ?", (settings, name))
    else:
        db.execute("INSERT INTO setting_templates (name, settings, created_at) VALUES (?, ?, ?)",
                   (name, settings, now_ts()))
    return list_templates(request)


@router.delete("/setting-templates/{template_id}")
def delete_template(template_id: int, request: Request):
    db = get_db(request)
    db.execute("DELETE FROM setting_templates WHERE id = ?", (template_id,))
    return {"ok": True}
