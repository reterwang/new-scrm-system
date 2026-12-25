"""新好友建群的账号、通讯录和微灵命令隔离验证。"""
from unittest import TestCase
from unittest.mock import patch

from server import new_friend_groups, wecom


class NewFriendGroupTests(TestCase):
    def setUp(self):
        self.account = {"id": 1, "user_id": "100", "node_ip": "10.0.0.1",
                        "client_id": 3, "http_port": 18161, "logged_in": 1}
        self.commands = []

    def command(self, node_ip, client_id, command, data, **kwargs):
        self.commands.append((node_ip, client_id, command, data, kwargs))
        if command == 11035:
            return {"data": {"user_id": "100"}}
        if command == 11036:
            page = data["page_num"]
            if page == 1:
                return {"data": {"user_list": [
                    {"user_id": "100", "username": "自己"},
                    {"user_id": "300", "username": "同事"},
                    {"user_id": "999", "username": "客户", "is_external": True},
                ], "has_more": True}}
            return {"data": {"user_list": [{"user_id": "301", "username": "另一同事"}], "has_more": False}}
        if command == 11058:
            return {"data": {"roomid": "group1", "createruin": "100", "success_add_vidlist": ["200", "300"]}}
        raise AssertionError(f"unexpected command {command}")

    def test_directory_uses_correct_account_and_excludes_external_users(self):
        with patch.object(wecom, "exec_command", side_effect=self.command):
            members = new_friend_groups.read_internal_contacts(self.account)
        self.assertEqual({item["userId"] for item in members}, {"300", "301"})
        self.assertEqual([item[2] for item in self.commands], [11035, 11036, 11036, 11035])
        self.assertTrue(all(item[4]["http_port"] == 18161 for item in self.commands))

    def test_group_invites_customer_and_colleague_without_creator(self):
        checkpoints = []
        with patch.object(wecom, "exec_command", side_effect=self.command):
            result = new_friend_groups.create_group(
                self.account, "200", "S:100_200", [{"userId": "300", "name": "同事"}],
                before_create=checkpoints.append,
            )
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["group_id"], "R:group1")
        create = next(item for item in self.commands if item[2] == 11058)
        self.assertEqual(create[3], ["200", "300"])
        self.assertEqual(checkpoints[0]["member_ids"], ["100", "200", "300"])
        self.assertEqual(create[4]["http_port"], 18161)

    def test_unconfirmed_members_keep_real_group_id_for_review(self):
        def missing_member(*args, **kwargs):
            result = self.command(*args, **kwargs)
            if args[2] == 11058:
                result["data"]["success_add_vidlist"] = ["200"]
            return result
        with patch.object(wecom, "exec_command", side_effect=missing_member), \
                patch.object(wecom, "group_members", side_effect=TypeError("查询响应格式不完整")):
            with self.assertRaises(new_friend_groups.GroupOutcomeUnknown) as caught:
                new_friend_groups.create_group(self.account, "200", "S:100_200", [{"userId": "300"}])
        self.assertEqual(caught.exception.result["group_id"], "R:group1")
        self.assertFalse(caught.exception.result["confirmed"])
        self.assertEqual(caught.exception.result["missing_member_ids"], ["300"])

    def test_unavailable_member_never_submits_create(self):
        with patch.object(wecom, "exec_command", side_effect=self.command):
            with self.assertRaises(new_friend_groups.GroupNotReady):
                new_friend_groups.create_group(self.account, "200", "S:100_200", [{"userId": "404"}])
        self.assertNotIn(11058, [item[2] for item in self.commands])

    def test_fixed_members_can_include_peer_self_and_duplicates(self):
        members = [{"userId": "200"}, {"userId": "300"}, {"userId": "100"}, {"userId": "300"}]
        with patch.object(wecom, "exec_command", side_effect=self.command):
            result = new_friend_groups.create_group(self.account, "200", "S:100_200", members)
        self.assertTrue(result["confirmed"])
        create = next(item for item in self.commands if item[2] == 11058)
        self.assertEqual(create[3], ["200", "300"])

    def test_only_private_participants_cannot_form_a_group(self):
        with patch.object(wecom, "exec_command", side_effect=self.command):
            with self.assertRaisesRegex(new_friend_groups.GroupNotReady, "至少再选择一位同事"):
                new_friend_groups.create_group(
                    self.account, "200", "S:100_200", [{"userId": "200"}, {"userId": "100"}])
        self.assertNotIn(11058, [item[2] for item in self.commands])

    def test_roomid_only_response_is_confirmed_from_actual_members(self):
        def roomid_only(*args, **kwargs):
            result = self.command(*args, **kwargs)
            return {"code": 200, "data": {"roomid": "group1"}} if args[2] == 11058 else result
        members = [{"userId": value} for value in ("100", "200", "300")]
        with patch.object(wecom, "exec_command", side_effect=roomid_only), \
                patch.object(wecom, "group_members", return_value=members) as query:
            result = new_friend_groups.create_group(self.account, "200", "S:100_200", [{"userId": "300"}])
        self.assertTrue(result["confirmed"])
        self.assertEqual(result["creator_id"], "")
        self.assertEqual(result["member_ids"], ["100", "200", "300"])
        query.assert_called_once_with("10.0.0.1", 3, "R:group1", http_port=18161)

    def test_roomid_without_all_members_remains_unknown(self):
        def roomid_only(*args, **kwargs):
            result = self.command(*args, **kwargs)
            return {"data": {"roomid": "group1"}} if args[2] == 11058 else result
        with patch.object(wecom, "exec_command", side_effect=roomid_only), \
                patch.object(wecom, "group_members", return_value=[{"userId": "100"}]):
            with self.assertRaises(new_friend_groups.GroupOutcomeUnknown) as caught:
                new_friend_groups.create_group(self.account, "200", "S:100_200", [{"userId": "300"}])
        self.assertFalse(caught.exception.result["confirmed"])
        self.assertEqual(caught.exception.result["missing_member_ids"], ["200", "300"])

    def test_different_reported_creator_is_not_accepted(self):
        def different_creator(*args, **kwargs):
            result = self.command(*args, **kwargs)
            if args[2] == 11058:
                result["data"].update(createruin="999", success_add_vidlist=["100", "200", "300"])
            return result
        with patch.object(wecom, "exec_command", side_effect=different_creator), \
                patch.object(wecom, "group_members") as query:
            with self.assertRaises(new_friend_groups.GroupOutcomeUnknown):
                new_friend_groups.create_group(self.account, "200", "S:100_200", [{"userId": "300"}])
        query.assert_not_called()

    def test_group_command_uses_active_backend_gate(self):
        with patch.object(wecom, "exec_send_command", return_value=None) as send:
            with self.assertRaises(wecom.WelingError):
                wecom.exec_command("10.0.0.1", 3, 11058, ["200", "300"])
        send.assert_called_once()
