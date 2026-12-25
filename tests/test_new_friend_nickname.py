"""只模拟微灵响应，核对客户原始昵称的来源与账号、对方身份。"""
from __future__ import annotations

import unittest
from unittest.mock import call, patch

from server import wecom


class NewFriendNicknameTests(unittest.TestCase):
    def setUp(self):
        self.peer = "1688800000001"
        self.own = "1688899999999"
        self.account = {"id": 90, "node_ip": "offline-node", "client_id": 7, "http_port": 19160,
                        "user_id": self.own, "username": "我方企微名称"}
        self.command = patch.object(wecom, "exec_command")
        self.exec = self.command.start()
        self.addCleanup(self.command.stop)

    def response(self, **fields):
        return {"data": {"user_id": self.peer, **fields}}

    def lookup(self):
        return wecom.lookup_user_nickname("offline-node", 7, self.peer, http_port=19160,
                                          self_id=self.own, self_name=self.account["username"])

    def test_existing_display_name_keeps_remark_and_corp_rules(self):
        self.exec.return_value = self.response(username="原始昵称", name="原展示名", remark="人工备注",
                                                external_corp_name="公司")
        result = wecom.lookup_user("offline-node", 7, self.peer, http_port=19160)
        self.assertEqual(result, {"user_id": self.peer, "name": "人工备注", "nickname": "原始昵称"})
        self.exec.return_value = self.response(username="原始昵称", name="原展示名", external_corp_name="公司")
        result = wecom.lookup_user("offline-node", 7, self.peer, http_port=19160)
        self.assertEqual(result["name"], "原展示名@公司")
        self.assertEqual(result["nickname"], "原始昵称")

    def test_raw_username_then_nickname_ignores_remark_display_name_and_corp(self):
        for fields, expected in (({"username": "原始昵称", "nickname": "备用昵称"}, "原始昵称"),
                                 ({"username": " ", "nickname": "备用昵称"}, "备用昵称"),
                                 ({"username": self.peer, "nickname": "有效昵称"}, "有效昵称"),
                                 ({"username": 123, "nickname": "有效昵称"}, "有效昵称"),
                                 ({"nickname": "  客户昵称  "}, "客户昵称"), ({}, "")):
            with self.subTest(fields=fields):
                self.exec.return_value = self.response(**fields, remark="人工备注", name="展示名称",
                                                       display_name="其他展示名", external_corp_name="公司")
                self.assertEqual(self.lookup(), expected)
        self.exec.assert_called_with("offline-node", 7, wecom.LOOKUP_USER_COMMAND, {"user_id": self.peer},
                                     http_port=19160, timeout=4.0, get_data=True)

    def test_invalid_or_empty_nickname_does_not_fall_back_to_other_names(self):
        for name in ("", " ", self.peer, self.own, self.account["username"], "未知用户", "无昵称", "客户",
                     "unknown", "null", "S:123_456", "wxid_abcdefghijkl", "123456", None, {"name": "客户昵称"}):
            with self.subTest(name=name):
                self.exec.return_value = self.response(username=name, remark="不能使用的备注", name="不能使用的名称")
                self.assertEqual(self.lookup(), "")

    def test_failed_or_wrong_peer_lookup_is_distinct_from_empty_nickname(self):
        for result in (None, {}, {"data": []}, {"data": {"user_id": "another-peer", "username": "错误用户"}},
                       self.response(username="昵称", error_code=1)):
            with self.subTest(result=result):
                self.exec.return_value = result
                with self.assertRaises(wecom.WelingError):
                    self.lookup()
        self.exec.side_effect = wecom.WelingError("offline request failed")
        with self.assertRaises(wecom.WelingError):
            self.lookup()
        self.exec.side_effect = None
        self.exec.return_value = self.response(username="")
        self.assertEqual(self.lookup(), "")

    def test_read_peer_nickname_verifies_account_at_current_endpoint(self):
        self.exec.side_effect = [{"data": {"user_id": self.own, "username": "当前我方名称"}},
                                 self.response(username="真实客户昵称", remark="客户备注")]
        self.assertEqual(wecom.read_peer_nickname(self.account, self.peer), "真实客户昵称")
        self.assertEqual(self.exec.call_args_list, [
            call("offline-node", 7, wecom.PROBE_COMMAND, {}, http_port=19160, timeout=4.0, get_data=True),
            call("offline-node", 7, wecom.LOOKUP_USER_COMMAND, {"user_id": self.peer},
                 http_port=19160, timeout=4.0, get_data=True),
        ])

    def test_wrong_or_missing_account_never_queries_contact(self):
        for response in ({"data": {"user_id": "another-own", "username": "其他账号"}}, {"data": {}}, None,
                         {"data": {"user_id": self.own, "error_code": 1}}):
            with self.subTest(response=response):
                self.exec.reset_mock()
                self.exec.return_value = response
                with self.assertRaises(wecom.WelingError):
                    wecom.read_peer_nickname(self.account, self.peer)
                self.assertEqual(self.exec.call_count, 1)
                self.assertEqual(self.exec.call_args.args[2], wecom.PROBE_COMMAND)
        for account in ({**self.account, "user_id": ""}, {**self.account, "client_id": 0},
                        {**self.account, "client_id": "invalid"}, {**self.account, "node_ip": ""},
                        {**self.account, "user_id": self.peer}):
            with self.subTest(account=account):
                self.exec.reset_mock()
                with self.assertRaises(wecom.WelingError):
                    wecom.read_peer_nickname(account, self.peer)
                self.exec.assert_not_called()

    def test_current_or_saved_own_name_cannot_be_used_as_customer_nickname(self):
        for nickname in ("当前我方名称", self.account["username"]):
            with self.subTest(nickname=nickname):
                self.exec.side_effect = [{"data": {"user_id": self.own, "username": "当前我方名称"}},
                                         self.response(username=nickname)]
                self.assertEqual(wecom.read_peer_nickname(self.account, self.peer), "")


if __name__ == "__main__":
    unittest.main()
