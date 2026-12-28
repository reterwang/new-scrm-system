"""分组设置和模板。

设置按分组（工作台）保存，一个分组一份；加入这个分组的账号都按这份设置工作。
模板是一份设置的命名快照，保存后可以载入到任何分组。
"""
from __future__ import annotations

import json
from typing import Any

from .db import Database, now_ts

DEFAULT_NEW_FRIEND_GROUP_GREETING = "咱们以后找货买货都在群里讨论哈~"
NEW_FRIEND_GROUP_GREETING_MAX_LENGTH = 4000

# 新分组的初始设置：所有开关默认关闭，由使用者按需打开
DEFAULT_SETTINGS: dict[str, Any] = {
    "settingAi": False,
    # AI 建议回复开启后可单独启用日报，按北京时间每天汇总前一天
    "settingAiUsageReport": False,
    "aiUsageReportTime": "09:00",
    # 只有显式勾选的账号参与每日推送；空列表不推送，新加入账号不自动选中
    "aiUsageReportAccounts": [],
    "aiUsageReportBot": 0,
    "aiUsageReportChat": "",
    "aiUsageReportChatName": "",
    "settingSku": False,
    "settingNotify": False,
    # 各功能选用的资产。AI 建议回复使用通用设置里的 AI Runtime 地址，不需要选资产
    "skuAsset": "",
    "notifyAsset": "",
    # SKU 补全
    # 使用的模型，默认和自由市场系统现场使用的一致
    "skuModel": "deepseek-v4-flash",
    # 读写求购表用的飞书机器人资产
    "skuTableAsset": "",
    # 求购表：选用哪个飞书表资产（资产 ID）。表地址由它在保存设置时填进 skuTableUrl
    "skuTableId": 0,
    # 求购表的地址，需要带上 table 参数。运行时读的是这个值，不要直接在页面上修改
    "skuTableUrl": "",
    # 补全后往哪个飞书群发提醒、用哪个机器人发、@ 群里的哪些成员
    "skuNotifyAsset": "",
    "skuNotifyChat": "",
    "skuNotifyMembers": [],
    # 读表发消息：定时读飞书多维表，把到点的记录用企微发出去。两种表各有一组设置，开关默认关闭
    "settingTableSendFree": False,
    "settingTableSendService": False,
    # 自由市场挑货记录表：选用哪个飞书表资产、读写表的机器人。发送账号不用选，由分组里在目标群里的账号发送
    "tableSendFreeTableId": 0,
    "tableSendFreeUrl": "",
    "tableSendFreeBot": "",
    # 客服发消息表：选用哪个飞书表资产、读写表的机器人。发送账号按表里的「发送方ID」决定
    "tableSendServiceTableId": 0,
    "tableSendServiceUrl": "",
    "tableSendServiceBot": "",
    # 进群指引：客户问了进群、并且我方先发过欢迎语时，自动发两张图片。只对私聊生效
    "settingJoinGuide": False,
    # 我方发出的哪句话算是欢迎语
    "joinGuideWelcomeKeyword": "贸易群的流程",
    # 客户的哪些话算是问进群，每一行一个
    "joinGuideKeywords": ["怎么进群", "进贸易群", "怎么加群贸易", "如何进群", "怎么加入贸易群", "贸易群怎么进", "侠客联盟"],
    # 要发送的两张图片（data/media 里的文件名），按顺序发送
    "joinGuideImages": ["join-group-guide-1.png", "join-group-guide-2.png"],
    # 新好友对话流程固定；建群后的入群招呼语可单独编辑
    "settingNewFriend": False,
    "newFriendAsset": 0,
    "newFriendGroupGreeting": DEFAULT_NEW_FRIEND_GROUP_GREETING,
    # 每个本系统账号选用的企微内部成员，不是飞书成员：{账号ID字符串: [{userId, name}]}
    "newFriendMembers": {},
    "newFriendTableId": 0,
    "newFriendTableUrl": "",
    "newFriendTableBot": 0,
    # 三种流程结束结果共用一个飞书群；两项都空时不发提醒
    "newFriendResultBot": 0,
    "newFriendResultChat": "",
    # 这个分组选用的白名单（白名单的 ID）。为空表示不使用白名单
    "whitelistId": "",
    # 各功能的作用范围，见 SCOPE_OPTIONS
    "aiScope": ["private", "allGroups"],
    "skuScope": ["private", "whitelistGroups"],
    "notifyScope": ["whitelistGroups"],
    # 消息群提醒
    "notifyChat": "",
    # 提醒方式：是否 @ 固定成员，是否 @ 账号所有者
    "notifyAtMembers": False,
    "notifyAtOwner": False,
    "notifyMembers": [],
    # 每个企微账号对应的飞书成员：{账号ID: 飞书成员 open_id}
    "notifyOwners": {},
    "notifyDelayMinutes": 0,
    # 快捷输入不再放在设置里，而是存在 quick_inputs 表（见 quick_input_api.py）。
    # 这里保留一个空的 quickReplies：旧分组设置和模板里的文字快捷回复会在启动时迁移到那张表
    "quickReplies": [],
}

# 新分组默认带的快捷输入
DEFAULT_QUICK_INPUTS = ["您好，欢迎咨询。请问有什么可以帮您？", "收到，我先为您核实一下订单信息，请稍等。", "您的反馈已记录，我们会尽快跟进处理。"]

BOOL_KEYS = ("settingAi", "settingAiUsageReport", "settingSku", "settingNotify", "notifyAtMembers", "notifyAtOwner",
             "settingTableSendFree", "settingTableSendService", "settingJoinGuide", "settingNewFriend")

# 功能的作用范围。全部群聊和白名单的群聊互斥：处理全部群聊时用不到白名单
SCOPE_PRIVATE = "private"
SCOPE_ALL_GROUPS = "allGroups"
SCOPE_WHITELIST_GROUPS = "whitelistGroups"
SCOPE_OPTIONS = (
    (SCOPE_PRIVATE, "私聊"),
    (SCOPE_ALL_GROUPS, "全部群聊"),
    (SCOPE_WHITELIST_GROUPS, "白名单的群聊"),
)
# 有作用范围的功能：(设置里的键, 功能名称)
SCOPED_FEATURES = (
    ("settingAi", "aiScope", "AI 建议回复"),
    ("settingSku", "skuScope", "SKU 补全"),
    ("settingNotify", "notifyScope", "消息群提醒"),
)

# 设置里选用飞书表的地方：(功能开关, 选用的飞书表资产 ID, 保存时同步的表地址, 功能名称)。
# 表地址不在页面上填写：保存设置时按选中的飞书表资产填进地址键；各运行时再按资产 ID 读取最新地址。
# 用哪个机器人读写这张表由各自旁边的机器人下拉框决定，和飞书表资产无关
TABLE_REFS = (
    ("settingSku", "skuTableId", "skuTableUrl", "SKU 补全"),
    ("settingTableSendFree", "tableSendFreeTableId", "tableSendFreeUrl", "自由市场读表发消息"),
    ("settingTableSendService", "tableSendServiceTableId", "tableSendServiceUrl", "客服读表发消息"),
    ("settingNewFriend", "newFriendTableId", "newFriendTableUrl", "新好友"),
)


def clean_scope(value: Any) -> list[str]:
    """整理一个功能的作用范围：去掉不认识的项；「全部群聊」和「白名单的群聊」同时存在时只保留「全部群聊」。"""
    chosen = [key for key, _ in SCOPE_OPTIONS if key in (value or [])]
    if SCOPE_ALL_GROUPS in chosen:
        return [item for item in chosen if item != SCOPE_WHITELIST_GROUPS]
    return chosen


def scope_error(settings: dict[str, Any]) -> str:
    """检查各个功能的作用范围，返回第一条不符合要求的原因；都符合时返回空字符串。"""
    for switch, scope_key, label in SCOPED_FEATURES:
        if settings[switch] and not settings[scope_key]:
            return f"「{label}」需要选择至少一项作用范围"
    if settings["whitelistId"]:
        return ""
    for switch, scope_key, label in SCOPED_FEATURES:
        if settings[switch] and SCOPE_WHITELIST_GROUPS in settings[scope_key]:
            return f"「{label}」的作用范围包含「白名单的群聊」，需要先为这个分组选择一份白名单"
    return ""


def new_friend_greeting_error(settings: dict[str, Any]) -> str:
    """入群招呼语只在功能开启时必填；不截断或替换用户输入。"""
    if not settings["settingNewFriend"]:
        return ""
    greeting = settings["newFriendGroupGreeting"]
    if not greeting.strip():
        return "「新好友」需要填写入群招呼语"
    if len(greeting) > NEW_FRIEND_GROUP_GREETING_MAX_LENGTH:
        return f"「新好友」入群招呼语最多{NEW_FRIEND_GROUP_GREETING_MAX_LENGTH}字"
    return ""


def clean_ai_usage_report_accounts(value: Any) -> list[int]:
    """只保留显式选择的正整数账号 ID，去重并保留顺序；空值不表示全部账号。"""
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(account_id for account_id in value if type(account_id) is int and account_id > 0))


def clean_settings(value: dict[str, Any] | None) -> dict[str, Any]:
    """把一份设置补齐缺失的键，并去掉不认识的键。"""
    value = value if isinstance(value, dict) else {}
    result = dict(DEFAULT_SETTINGS)
    for key in DEFAULT_SETTINGS:
        if key in value and value[key] is not None:
            result[key] = value[key]
    for key in BOOL_KEYS:
        result[key] = bool(result[key])
    result["notifyOwners"] = {str(k): str(v) for k, v in (result["notifyOwners"] or {}).items() if v}
    result["quickReplies"] = [str(x) for x in result["quickReplies"] if str(x).strip()]
    # 每个 @ 的成员保存为 {openId, name}，发提醒时要用到 ID
    result["notifyMembers"] = [
        {"openId": str(item.get("openId") or ""), "name": str(item.get("name") or "")}
        for item in result["notifyMembers"] if isinstance(item, dict) and item.get("openId")
    ]
    result["notifyDelayMinutes"] = max(0, min(1440, int(result["notifyDelayMinutes"] or 0)))
    # SKU 补全提醒时 @ 的成员，格式和消息群提醒一样
    result["skuNotifyMembers"] = [
        {"openId": str(item.get("openId") or ""), "name": str(item.get("name") or "")}
        for item in result["skuNotifyMembers"] if isinstance(item, dict) and item.get("openId")
    ]
    for key in ("skuAsset", "notifyAsset", "notifyChat", "skuModel", "skuTableAsset", "skuTableUrl", "skuNotifyAsset", "skuNotifyChat",
                "tableSendFreeUrl", "tableSendServiceUrl", "joinGuideWelcomeKeyword"):
        result[key] = str(result[key] or "")
    result["aiUsageReportAccounts"] = clean_ai_usage_report_accounts(result["aiUsageReportAccounts"])
    result["aiUsageReportBot"] = int(result["aiUsageReportBot"] or 0)
    for key in ("aiUsageReportTime", "aiUsageReportChat", "aiUsageReportChatName"):
        result[key] = str(result[key] or "").strip()
    result["skuTableAsset"] = int(result["skuTableAsset"] or 0)
    result["skuNotifyAsset"] = int(result["skuNotifyAsset"] or 0)
    result["whitelistId"] = int(result["whitelistId"] or 0)
    result["tableSendFreeBot"] = int(result["tableSendFreeBot"] or 0)
    result["joinGuideWelcomeKeyword"] = str(result["joinGuideWelcomeKeyword"] or "")
    result["joinGuideKeywords"] = [str(item).strip() for item in result["joinGuideKeywords"] if str(item).strip()]
    result["joinGuideImages"] = [str(item).strip() for item in result["joinGuideImages"] if str(item).strip()]
    result["tableSendServiceBot"] = int(result["tableSendServiceBot"] or 0)
    for key in ("newFriendAsset", "newFriendTableBot", "newFriendResultBot"):
        result[key] = int(result[key] or 0)
    result["newFriendTableUrl"] = str(result["newFriendTableUrl"] or "").strip()
    result["newFriendResultChat"] = str(result["newFriendResultChat"] or "").strip()
    # 只有缺键时用默认招呼语；显式空值保留为空，交由保存接口校验。
    greeting = value.get("newFriendGroupGreeting", DEFAULT_NEW_FRIEND_GROUP_GREETING)
    result["newFriendGroupGreeting"] = "" if greeting is None else str(greeting)
    members = result["newFriendMembers"]
    result["newFriendMembers"] = {}
    for account_id, selected in (members.items() if isinstance(members, dict) else []):
        chosen = {}
        for item in selected if isinstance(selected, list) else []:
            if isinstance(item, dict) and (user_id := str(item.get("userId") or "").strip()):
                chosen[user_id] = {"userId": user_id, "name": str(item.get("name") or user_id).strip()}
        result["newFriendMembers"][str(account_id)] = list(chosen.values())
    for _, table_key, _, _ in TABLE_REFS:
        result[table_key] = int(result[table_key] or 0)
    for _, scope_key, _ in SCOPED_FEATURES:
        result[scope_key] = clean_scope(result[scope_key])
    return result


def feature_applies_to(settings: dict[str, Any], scope_key: str, conversation_id: str) -> bool:
    """某个功能是否处理这个会话，按它的作用范围判断。

    调用前应先确认这个功能已经打开。私聊只看「私聊」一项；
    群聊看「全部群聊」，或者「白名单的群聊」且这个群在选用的白名单里。
    """
    scope = settings[scope_key]
    if not str(conversation_id).startswith("R:"):
        return SCOPE_PRIVATE in scope
    if SCOPE_ALL_GROUPS in scope:
        return True
    if SCOPE_WHITELIST_GROUPS in scope:
        return str(conversation_id) in set(settings.get("_whitelist") or [])
    return False


def load_settings(db: Database, workspace_id: int | None, with_whitelist: bool = False) -> dict[str, Any]:
    """读取一个分组的设置；没有指定分组时返回默认设置。

    with_whitelist 为真时，顺带带上这个分组选用的白名单里的群，供功能判断使用。
    这份名单只放在返回值里，不会随设置保存。
    """
    if workspace_id is None:
        return clean_settings(None)
    row = db.query_one("SELECT settings FROM workspaces WHERE id = ?", (workspace_id,))
    if not row or not row["settings"]:
        settings = clean_settings(None)
    else:
        try:
            settings = clean_settings(json.loads(row["settings"]))
        except ValueError:
            settings = clean_settings(None)
    if with_whitelist and settings["whitelistId"]:
        from .whitelist import load_group_ids
        settings["_whitelist"] = load_group_ids(db, settings["whitelistId"])
    return settings


def prune_ai_usage_report_accounts(db: Database, workspace_id: int) -> None:
    """账号移组后仅清理日报账号选择；空列表不回填，保留其他设置原文。"""
    row = db.query_one("SELECT settings FROM workspaces WHERE id = ?", (workspace_id,))
    if not row or not row["settings"]:
        return
    settings = json.loads(row["settings"])
    selected = settings.get("aiUsageReportAccounts", [])
    account_ids = {int(item["account_id"]) for item in db.query_all(
        "SELECT account_id FROM workspace_accounts WHERE workspace_id = ?", (workspace_id,))}
    kept = [account_id for account_id in clean_ai_usage_report_accounts(selected) if account_id in account_ids]
    if kept != selected:
        settings["aiUsageReportAccounts"] = kept
        db.execute("UPDATE workspaces SET settings = ? WHERE id = ?",
                   (json.dumps(settings, ensure_ascii=False), workspace_id))


def prune_new_friend_members(db: Database, workspace_id: int) -> None:
    """账号移组后清除原分组为它选的固定成员，保留其余设置原文。"""
    row = db.query_one("SELECT settings FROM workspaces WHERE id = ?", (workspace_id,))
    if not row or not row["settings"]:
        return
    settings = json.loads(row["settings"])
    members = settings.get("newFriendMembers") or {}
    account_ids = {str(item["account_id"]) for item in db.query_all(
        "SELECT account_id FROM workspace_accounts WHERE workspace_id = ?", (workspace_id,))}
    kept = {key: value for key, value in members.items() if key in account_ids}
    if kept != members:
        settings["newFriendMembers"] = kept
        db.execute("UPDATE workspaces SET settings = ? WHERE id = ?",
                   (json.dumps(settings, ensure_ascii=False), workspace_id))


def workspace_settings_for_account(db: Database, account_id: int | str, with_whitelist: bool = False) -> dict[str, Any]:
    """一个账号所属分组的设置。账号不在任何分组里时返回默认设置。"""
    row = db.query_one(
        "SELECT w.id FROM workspaces w JOIN workspace_accounts wa ON wa.workspace_id = w.id WHERE wa.account_id = ?",
        (int(account_id),),
    )
    return load_settings(db, int(row["id"]) if row else None, with_whitelist)
