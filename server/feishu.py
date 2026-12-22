"""飞书机器人的接口调用。

用机器人的应用 ID 和密钥换取访问令牌，然后读取机器人在哪些群、群里有哪些成员。
发消息也在这个模块里。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

BASE_URL = "https://open.feishu.cn/open-apis"


class FeishuError(Exception):
    """飞书接口调用失败。"""


class FeishuBot:
    """一个飞书机器人。app_id 和 app_secret 来自资产里保存的值。"""

    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.app_secret = app_secret
        self._token = ""
        self._token_expires_at = 0.0

    def _raw(self, method: str, path: str, payload: dict | None = None, token: str = "") -> dict[str, Any]:
        url = BASE_URL + path
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        # 不走系统代理，和自由市场系统的做法一致
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=15) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            raise FeishuError(f"飞书接口返回 HTTP {exc.code}") from exc
        except OSError as exc:
            raise FeishuError(f"无法连接飞书：{exc}") from exc
        try:
            return json.loads(body.decode("utf-8"))
        except ValueError as exc:
            raise FeishuError("飞书接口返回的内容无法解析") from exc

    def token(self) -> str:
        """访问令牌，有效期内重复使用。"""
        import time
        if self._token and self._token_expires_at > time.time() + 60:
            return self._token
        result = self._raw("POST", "/auth/v3/tenant_access_token/internal",
                           {"app_id": self.app_id, "app_secret": self.app_secret})
        if result.get("code") not in (0, "0"):
            raise FeishuError(f"获取飞书访问令牌失败：{result.get('msg') or result.get('code')}")
        self._token = str(result.get("tenant_access_token") or "")
        if not self._token:
            raise FeishuError("飞书没有返回访问令牌")
        self._token_expires_at = time.time() + int(result.get("expire") or 7200)
        return self._token

    def request(self, method: str, path: str, payload: dict | None = None) -> dict[str, Any]:
        """带令牌调用接口，返回 data 部分。"""
        result = self._raw(method, path, payload, self.token())
        if result.get("code") not in (0, "0"):
            raise FeishuError(f"飞书接口调用失败：{result.get('msg') or result.get('code')}")
        data = result.get("data")
        return data if isinstance(data, dict) else {}

    def _pages(self, path: str, params: dict[str, str]) -> list[dict[str, Any]]:
        """按分页读完一个列表接口。"""
        items: list[dict[str, Any]] = []
        seen_tokens: set[str] = set()
        for _ in range(100):
            data = self.request("GET", path + "?" + urllib.parse.urlencode(params))
            items.extend(item for item in data.get("items") or [] if isinstance(item, dict))
            if not data.get("has_more"):
                break
            page_token = str(data.get("page_token") or "")
            if not page_token or page_token in seen_tokens:
                break
            seen_tokens.add(page_token)
            params = {**params, "page_token": page_token}
        return items

    def groups(self) -> list[dict[str, str]]:
        """机器人所在的全部群。"""
        groups: dict[str, dict[str, str]] = {}
        for item in self._pages("/im/v1/chats", {"page_size": "100"}):
            chat_id = str(item.get("chat_id") or "")
            if chat_id.startswith("oc_"):
                groups[chat_id] = {"chatId": chat_id, "name": str(item.get("name") or "未命名群")}
        return sorted(groups.values(), key=lambda group: group["name"])

    def members(self, chat_id: str) -> list[dict[str, str]]:
        """一个群里的全部成员。"""
        path = "/im/v1/chats/" + urllib.parse.quote(chat_id, safe="") + "/members"
        members: dict[str, dict[str, str]] = {}
        for item in self._pages(path, {"member_id_type": "open_id", "page_size": "100"}):
            member_id = str(item.get("member_id") or "")
            if member_id.startswith("ou_"):
                members[member_id] = {"openId": member_id, "name": str(item.get("name") or "未命名成员")}
        return sorted(members.values(), key=lambda member: member["name"])

    def send_text(self, chat_id: str, text: str, at_open_ids: list[str] | None = None) -> str:
        """往群里发一条文字消息，可以 @ 人。返回消息 ID。"""
        at_open_ids = at_open_ids or []
        # 被看到的内容是 <at user_id="..."></at>，飞书会把它显示成 @某人
        content = " ".join(f'<at user_id="{open_id}"></at>' for open_id in at_open_ids)
        if content and text:
            content += " "
        content += text
        data = self.request("POST", "/im/v1/messages?receive_id_type=chat_id", {
            "receive_id": chat_id,
            "msg_type": "text",
            "content": json.dumps({"text": content}, ensure_ascii=False),
        })
        return str(data.get("message_id") or "")

    def send_card(self, chat_id: str, card: dict[str, Any]) -> str:
        """往群里发一张卡片，返回消息 ID。"""
        data = self.request("POST", "/im/v1/messages?receive_id_type=chat_id", {
            "receive_id": chat_id,
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        })
        return str(data.get("message_id") or "")

    def table_records(self, base_token: str, table_id: str) -> list[dict[str, Any]]:
        """读出多维表里一张表的全部记录，每条记录的 fields 是「列名 -> 值」。"""
        return self._pages(
            f"/bitable/v1/apps/{urllib.parse.quote(base_token, safe='')}/tables/{urllib.parse.quote(table_id, safe='')}/records",
            {"page_size": "500"},
        )

    def table_fields(self, base_token: str, table_id: str) -> list[str]:
        """多维表里一张表有哪些列，返回列名。"""
        return [str(field.get("field_name") or "") for field in self._pages(
            f"/bitable/v1/apps/{urllib.parse.quote(base_token, safe='')}/tables/{urllib.parse.quote(table_id, safe='')}/fields",
            {"page_size": "100"},
        ) if field.get("field_name")]

    def search_records(self, base_token: str, table_id: str, field: str, value: str) -> list[dict[str, Any]]:
        """按某一列的值查找记录，返回匹配的记录。"""
        return list(self._record_pages(
            "POST", base_token, table_id, "search",
            {"filter": {"conjunction": "and", "conditions": [{"field_name": field, "operator": "is", "value": [value]}]}},
        ))

    def records_due_today(self, base_token: str, table_id: str, date_field: str, date_ms: int) -> list[dict[str, Any]]:
        """读出某一列是某个日期的记录，附带每条记录的最后修改时间。"""
        return list(self._record_pages(
            "POST", base_token, table_id, "search",
            {"filter": {"conjunction": "and", "conditions": [
                {"field_name": date_field, "operator": "is", "value": ["ExactDate", str(int(date_ms))]}]},
             "automatic_fields": True},
        ))

    def download_media(self, file_token: str, max_bytes: int = 25 * 1024 * 1024) -> bytes:
        """下载多维表「附件」列里的一个文件，返回文件内容。"""
        token = urllib.parse.quote(str(file_token or "").strip(), safe="")
        if not token:
            raise FeishuError("附件没有 file_token")
        request = urllib.request.Request(BASE_URL + f"/drive/v1/medias/{token}/download", method="GET",
                                         headers={"Authorization": f"Bearer {self.token()}"})
        # 不走系统代理，和自由市场系统的做法一致
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=60) as response:
                data = response.read(max_bytes + 1)
        except urllib.error.HTTPError as exc:
            raise FeishuError(f"下载飞书附件失败（HTTP {exc.code}）") from exc
        except OSError as exc:
            raise FeishuError(f"无法连接飞书：{exc}") from exc
        if len(data) > max_bytes:
            raise FeishuError("飞书附件超过允许大小")
        if not data:
            raise FeishuError("飞书附件内容为空")
        return data

    def update_record(self, base_token: str, table_id: str, record_id: str, fields: dict[str, Any]) -> None:
        """修改一条记录的指定列。只改传入的列，其他列保持不变。"""
        self.request("PUT", self._records_path(base_token, table_id) + "/" + urllib.parse.quote(record_id, safe=""),
                     {"fields": fields})

    def create_record(self, base_token: str, table_id: str, fields: dict[str, Any]) -> str:
        """在表里新增一条记录，返回记录 ID。只新增，不改动已有的记录。"""
        data = self.request("POST", self._records_path(base_token, table_id), {"fields": fields})
        record = data.get("record")
        record_id = str(record.get("record_id") or "") if isinstance(record, dict) else ""
        if not record_id:
            raise FeishuError("飞书没有返回新建记录的 ID")
        return record_id

    def _records_path(self, base_token: str, table_id: str) -> str:
        return (f"/bitable/v1/apps/{urllib.parse.quote(base_token, safe='')}"
                f"/tables/{urllib.parse.quote(table_id, safe='')}/records")

    def _record_pages(self, method: str, base_token: str, table_id: str, endpoint: str, payload: dict | None) -> list[dict[str, Any]]:
        """按分页读完一个记录接口。"""
        items: list[dict[str, Any]] = []
        seen_tokens: set[str] = set()
        params: dict[str, str] = {"page_size": "100"}
        for _ in range(100):
            query = urllib.parse.urlencode(params)
            data = self.request(method, self._records_path(base_token, table_id) + "/" + endpoint + "?" + query, payload)
            page_items = data.get("items")
            if not isinstance(page_items, list):
                raise FeishuError("飞书分页返回的内容无法识别")
            items.extend(item for item in page_items if isinstance(item, dict))
            if not data.get("has_more"):
                break
            page_token = str(data.get("page_token") or "")
            if not page_token or page_token in seen_tokens:
                break
            seen_tokens.add(page_token)
            params["page_token"] = page_token
        return items
