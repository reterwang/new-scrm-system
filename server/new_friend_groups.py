"""新好友专属群：按企微 ID 解析固定成员，并用所属账号建群。"""
from __future__ import annotations

from typing import Any, Callable

from . import wecom

MAX_FIXED_MEMBERS = 30
PAGE_LIMIT = 100


class GroupNotReady(RuntimeError):
    """建群请求尚未发出，可以等配置或账号恢复后再试。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class GroupOutcomeUnknown(RuntimeError):
    """群已创建，但暂时无法确认全部成员是否加入。"""

    def __init__(self, result: dict):
        super().__init__("专属群成员尚未全部确认，请核对")
        self.result = result


def _identifier(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("成员标识无效")
    value = str(value).strip()
    if (not value or len(value) > 256 or value.startswith(("S:", "R:", "PS:", "PR:", "SIM:"))
            or any(char.isspace() or ord(char) < 32 for char in value)):
        raise ValueError("成员标识无效")
    return value


def _endpoint(account: dict) -> tuple[str, int, int | None, str]:
    try:
        account_id = _identifier(account.get("user_id"))
        client_id = int(account.get("client_id") or 0)
    except (TypeError, ValueError) as exc:
        raise GroupNotReady("account_unavailable", "企微账号信息不完整，请先确认账号已登录。") from exc
    node_ip = str(account.get("node_ip") or "").strip()
    if not node_ip or client_id <= 0 or account.get("logged_in") == 0:
        raise GroupNotReady("account_unavailable", "企微账号未登录或未绑定微灵。")
    return node_ip, client_id, account.get("http_port"), account_id


def _data(response: Any, label: str) -> dict:
    if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
        raise ValueError(f"{label}返回的数据格式无效")
    data = response["data"]
    if data.get("error_code") not in (None, "", 0, "0"):
        raise ValueError(f"{label}失败（错误码 {data['error_code']}）")
    return data


def _verify_account(account: dict) -> str:
    node_ip, client_id, http_port, expected = _endpoint(account)
    try:
        response = wecom.exec_command(node_ip, client_id, 11035, {}, http_port=http_port,
                                      get_data=True, timeout=10)
        info = _data(response, "读取当前企微账号")
        actual = _identifier(info.get("user_id") or info.get("userId"))
    except (wecom.WelingError, ValueError) as exc:
        raise GroupNotReady("account_unavailable", f"无法核对当前企微账号：{exc}") from exc
    if actual != expected:
        raise GroupNotReady("account_changed", "当前登录的企微账号与会话所属账号不一致。")
    return actual


def read_internal_contacts(account: dict) -> list[dict[str, str]]:
    """通过这个账号的微灵读取企业内部成员，不读取外部联系人。"""
    own_id = _verify_account(account)
    node_ip, client_id, http_port, _ = _endpoint(account)
    members: dict[str, dict[str, str]] = {}
    try:
        for page in range(1, PAGE_LIMIT + 1):
            response = wecom.exec_command(
                node_ip, client_id, 11036, {"page_num": page, "page_size": 100},
                http_port=http_port, get_data=True, timeout=15,
            )
            data = _data(response, "读取企业通讯录")
            items = data.get("user_list")
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise ValueError("企业通讯录列表格式无效")
            for item in items:
                if item.get("is_external") in (True, 1, "1") or item.get("kind") == "external":
                    continue
                user_id = _identifier(item.get("user_id") or item.get("uin"))
                if user_id == own_id:
                    continue
                name = (item.get("username") or item.get("realname") or item.get("nickname")
                        or item.get("remark") or user_id)
                members.setdefault(user_id, {
                    "userId": user_id,
                    "name": str(name).strip()[:200] or user_id,
                    "department": str(item.get("department_name") or "").strip()[:200],
                })
            more = data.get("has_more")
            if not isinstance(more, bool):
                total = data.get("total_page")
                if isinstance(total, str) and total.isdigit():
                    total = int(total)
                if type(total) is not int or total < 0 or total > PAGE_LIMIT:
                    raise ValueError("企业通讯录分页信息无效")
                more = page < total
            if not more:
                break
        else:
            raise ValueError("企业通讯录超过分页上限")
    except (wecom.WelingError, ValueError) as exc:
        raise GroupNotReady("directory_unavailable", f"无法读取企业通讯录：{exc}") from exc
    _verify_account(account)
    return sorted(members.values(), key=lambda member: (member["name"], member["userId"]))


def _member_nickname(account: dict, user_id: str, own_id: str) -> str:
    node_ip, client_id, http_port, _ = _endpoint(account)
    try:
        name = wecom.lookup_user_nickname(node_ip, client_id, user_id, http_port=http_port, self_id=own_id)
    except wecom.WelingError as exc:
        raise GroupNotReady("member_unavailable", f"无法解析成员 {user_id} 的昵称：{exc}") from exc
    if not name:
        raise GroupNotReady("member_nickname_missing", f"未查到成员 {user_id} 的有效昵称，请核对企微 ID")
    return name


def resolve_member(account: dict, user_id: str) -> dict[str, str]:
    """按当前账号解析一个企微 ID，仅返回已核对身份的真实昵称。"""
    member_id = _identifier(user_id)
    own_id = _verify_account(account)
    if member_id == own_id:
        raise ValueError("建群账号会自动加入群，请填写其他成员的企微 ID")
    name = _member_nickname(account, member_id, own_id)
    _verify_account(account)
    return {"userId": member_id, "name": name}


def create_group(account: dict, peer_id: str, conversation_id: str, fixed_members: list[dict],
                 before_create: Callable[[dict], None] | None = None) -> dict:
    """使用当前私聊账号新建专属群；请求发出后的异常需要人工核对。"""
    own_id = _verify_account(account)
    try:
        peer = _identifier(peer_id)
        if (not conversation_id.startswith("S:") or
                set(conversation_id[2:].split("_")) != {own_id, peer} or own_id == peer):
            raise ValueError("私聊双方身份不明确")
        if not isinstance(fixed_members, list) or len(fixed_members) > MAX_FIXED_MEMBERS:
            raise ValueError("固定成员格式无效")
        fixed = []
        for item in fixed_members:
            if not isinstance(item, dict):
                raise ValueError("固定成员格式无效")
            member = _identifier(item.get("userId") or item.get("user_id"))
            if member not in (own_id, peer) and member not in fixed:
                fixed.append(member)
        if not fixed:
            raise ValueError("固定成员中没有私聊双方之外的成员，请至少再填写并解析一位同事的 ID")
    except ValueError as exc:
        raise GroupNotReady("group_members_invalid", str(exc)) from exc

    for member in fixed:
        _member_nickname(account, member, own_id)
    _verify_account(account)
    node_ip, client_id, http_port, _ = _endpoint(account)
    invited = list(dict.fromkeys([peer, *fixed]))
    if before_create is not None:
        before_create({"member_ids": [own_id, *invited], "invited_member_ids": invited,
                       "account_user_id": own_id, "peer_id": peer,
                       "wecom_conversation_id": conversation_id})
    # 11058 的 data 是被邀请人数组，当前账号是创建者，不重复邀请。
    response = wecom.exec_command(node_ip, client_id, 11058, invited,
                                  http_port=http_port, get_data=True, timeout=30)
    data = _data(response, "创建专属群")
    room = str(data.get("roomid") or "").strip()
    if (not room or len(room) > 510 or room.startswith(("S:", "PS:", "PR:", "SIM:"))
            or any(char.isspace() or ord(char) < 32 for char in room)):
        raise RuntimeError("微灵没有返回有效的群 ID")
    group_id = room if room.startswith("R:") else "R:" + room
    creator = str(data.get("createruin") or "").strip()
    added = data.get("success_add_vidlist")
    confirmed = {str(value) for value in added if isinstance(value, (str, int)) and not isinstance(value, bool)} \
        if isinstance(added, list) else set()
    if creator:
        confirmed.add(creator)
    required = {own_id, peer, *fixed}
    warning = ""
    # 有些微灵版本只返回 roomid；在已验证的创建账号下查成员即可确认群已建立。
    if creator in ("", own_id) and not required.issubset(confirmed):
        try:
            confirmed.update(item["userId"] for item in wecom.group_members(
                node_ip, client_id, group_id, http_port=http_port,
            ))
        except Exception:
            # 建群请求已经返回群 ID；成员查询失败仍要把这个 ID 保留给写表和人工核对。
            warning = "member_confirmation_unavailable"
    result = {
        "group_id": group_id,
        "creator_id": creator,
        "confirmed": creator in ("", own_id) and required.issubset(confirmed),
        "member_ids": sorted(item for item in confirmed if item),
        "missing_member_ids": sorted(required - confirmed),
        "warning": warning,
    }
    if not result["confirmed"]:
        raise GroupOutcomeUnknown(result)
    return result
