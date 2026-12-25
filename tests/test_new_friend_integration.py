"""真实回调、消息分发与新好友队列的隔离集成验证。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


class NewFriendCallbackIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = TemporaryDirectory(prefix="qimu-new-friend-callback-")
        base = Path(cls.root.name)
        cls.environment = patch.dict(os.environ, {
            "QIMU_DATA_DIR": str(base / "runtime"),
            "QIMU_DEPLOY_DIR": str(base / "deploy"),
            "QIMU_INSTANCE_ID": "",
        })
        cls.environment.start()
        from server import runtime_paths
        cls.paths = patch.multiple(runtime_paths, DATA_DIR=base / "runtime", DEPLOY_DIR=base / "deploy",
                                   DB_PATH=base / "runtime" / "app.db", MEDIA_DIR=base / "runtime" / "media",
                                   SECRETS_PATH=base / "runtime" / "secrets.json", _active_initializer=None)
        cls.paths.start()
        from server import main, wecom
        from server.db import Database
        cls.main, cls.wecom, cls.Database = main, wecom, Database
        cls.original_db = main.app.state.db

    @classmethod
    def tearDownClass(cls):
        cls.main.app.state.db = cls.original_db
        cls.paths.stop()
        cls.environment.stop()
        cls.root.cleanup()

    def setUp(self):
        self.temp = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(self.temp.cleanup)
        self.db = self.Database(Path(self.temp.name) / "app.db")
        self.db.initialize(Path(__file__).resolve().parents[1] / "server" / "schema.sql")
        self.main.app.state.db = self.db
        self.own, self.peer = "1000000000000001", "3000000000000003"
        self.actual = f"S:{self.own}_{self.peer}"
        self.url = "https://example.feishu.cn/base/WzxEb6xqzaMYAKsVIAmcsdkinid?table=tblA3VYjWdCD6lCH"
        settings = {"settingNewFriend": True, "newFriendAsset": 13, "newFriendModel": "offline",
                    "newFriendMembers": {"90": [{"userId": "2000000000000002", "name": "同事"}]},
                    "newFriendTableId": 11, "newFriendTableUrl": self.url, "newFriendTableBot": 12}
        with self.db.transaction() as connection:
            connection.execute("INSERT INTO nodes VALUES ('10.0.0.1','',1,1)")
            connection.execute(
                "INSERT INTO accounts(id,node_ip,client_id,user_id,username,http_port,logged_in,created_at,updated_at) "
                "VALUES (90,'10.0.0.1',3,?,'客服',18160,1,1,1)", (self.own,))
            connection.execute("INSERT INTO workspaces(id,name,slug,settings,created_at) VALUES(1,'测试','test',?,1)",
                               (json.dumps(settings),))
            connection.execute("INSERT INTO workspace_accounts VALUES(90,1,1)")
            connection.execute("INSERT INTO assets(id,kind,name,config,created_at) VALUES(11,'table','客户表',?,1)",
                               (json.dumps({"url": self.url}),))
            connection.execute("INSERT INTO assets(id,kind,name,config,created_at) VALUES(12,'feishu','机器人',?,1)",
                               (json.dumps({"appId": "cli_offline"}),))
        for target, replacement in (
            ("server.wecom.ensure_node", None),
            ("server.wecom.ensure_account", 90),
            ("server.wecom.resolve_private_name", None),
            ("server.wecom.resolve_group_name", None),
        ):
            self.enterContext(patch(target, return_value=replacement))
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("禁止真实网络")))
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("禁止真实网络")))

    def notice(self, actual=None):
        return {"type": 11041, "client": 3, "data": {
            "conversation_id": actual or self.actual, "sender": "system", "account_wxid": self.own,
            "content": "你已添加了测试客户，现在可以开始聊天了。", "content_type": 0,
        }}

    def test_raw_notice_and_customer_reply_reach_durable_dispatch(self):
        self.assertEqual(self.main.process_callback(self.notice(), "10.0.0.1").status_code, 200)
        self.assertEqual(self.main.process_callback(self.notice(), "10.0.0.1").status_code, 200)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_sessions")[0], 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox")[0], 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages")[0], 1)
        notice = self.db.query_one("SELECT * FROM messages")
        self.assertEqual((notice["direction"], notice["message_type"]), ("system", "new_friend_notice"))
        self.assertEqual(notice["content"], self.notice()["data"]["content"])
        self.assertEqual(self.db.query_one("SELECT message_version FROM conversations")[0], 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM message_dispatch")[0], 0)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_inputs")[0], 0)
        reply = {"type": 11041, "client": 3, "data": {
            "conversation_id": self.actual, "sender": self.peer, "receiver": self.own,
            "content": "想看看机器", "content_type": 0, "server_id": "incoming-1", "is_self": False,
        }}
        self.assertEqual(self.main.process_callback(reply, "10.0.0.1").status_code, 200)
        self.assertEqual(self.main.process_callback(reply, "10.0.0.1").status_code, 200)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages")[0], 2)
        self.assertEqual(self.db.query_one("SELECT content FROM new_friend_inputs")[0], "想看看机器")
        self.assertEqual(self.db.query_one(
            "SELECT status FROM message_dispatch WHERE feature='new_friend'")[0], "done")
        from server import ai_runtime
        conversation_id = self.db.query_one("SELECT conversation_id FROM new_friend_sessions")[0]
        request = ai_runtime.build_request(self.db, conversation_id, "incoming-1")
        self.assertEqual(request["recent_messages"], [])
        self.assertNotIn(self.notice()["data"]["content"], request["prompt_context"])

    def test_group_message_that_mentions_addition_is_not_consumed(self):
        notices = (
            "你已添加了测试客户，现在可以开始聊天了。",
            "我通过了你的联系人验证请求，现在我们可以开始聊天了",
        )
        for index, content in enumerate(notices):
            with self.subTest(content=content):
                message = self.notice(f"R:group{index}")
                message["data"].update(sender="4000000000000004", server_id=f"group-{index}", content=content,
                                       message_type="text_control", content_type=1011,
                                       appinfo="add_openim_contact_delaywork_cmd5_verify_hello_group")
                self.assertIsNone(self.wecom.extract_new_friend_notice(message, "10.0.0.1"))
                self.assertEqual(self.main.process_callback(message, "10.0.0.1").status_code, 200)
                stored = self.db.query_one("SELECT direction, content FROM messages WHERE message_id=?",
                                           (f"group-{index}",))
                self.assertEqual((stored["direction"], stored["content"]), ("in", content))
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_sessions")[0], 0)

    def test_disabled_notice_displays_without_unread_identity_or_automatic_work(self):
        from types import SimpleNamespace
        from server import chat_api

        settings = json.loads(self.db.query_one("SELECT settings FROM workspaces WHERE id=1")[0])
        settings["settingNewFriend"] = False
        self.db.execute("UPDATE workspaces SET settings=? WHERE id=1", (json.dumps(settings),))
        event = self.notice()
        event["data"].update(content="你已添加了我，现在可以开始聊天了。", server_id="notice-1",
                              content_type=1011, message_type="text_control", is_self=True,
                              sender_name="不应成为客户姓名")
        with patch("server.message_dispatch.process_message", side_effect=AssertionError("通知不得分发")), \
                patch("server.wecom.store_message", side_effect=AssertionError("通知不得走普通存储")), \
                patch("server.wecom.record_message_received", side_effect=AssertionError("通知不是聊天活动")), \
                patch("server.wecom.resolve_private_name", side_effect=AssertionError("通知不得查询客户")):
            for _ in range(2):
                self.assertEqual(self.main.process_callback(event, "10.0.0.1").status_code, 200)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_sessions")[0], 0)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox")[0], 0)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_inputs")[0], 0)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM message_dispatch")[0], 0)
        stored = self.db.query_one("SELECT * FROM messages")
        self.assertEqual(stored["sender_id"], "system")
        self.assertEqual(json.loads(stored["raw_json"]), event)
        request = SimpleNamespace(app=self.main.app)
        conversation = chat_api.workspace_conversations("test", request)["conversations"][0]
        self.assertEqual((conversation["unread"], conversation["rawUnread"], conversation["pending"]), (0, 0, False))
        self.assertEqual((conversation["peerId"], conversation["name"]), ("", "未知客户"))
        self.assertEqual(conversation["messageVersion"], 1)
        messages = chat_api.conversation_messages(conversation["id"], request)["messages"]
        self.assertEqual(len(messages), 1)
        self.assertEqual((messages[0]["from"], messages[0]["text"], messages[0]["senderName"]),
                         ("system", event["data"]["content"], ""))

    def test_notice_fallback_key_is_stable_and_uses_available_time_fields(self):
        event = self.notice()
        first = self.wecom.extract_new_friend_notice(event, "10.0.0.1")["message_id"]
        event["client"] = 8
        event["data"].update(sender="other-system", receiver="ignored", is_self=True)
        self.assertEqual(self.wecom.extract_new_friend_notice(event, "10.0.0.2")["message_id"], first)
        for location in ("data", "event"):
            for field in ("send_time", "timestamp", "time", "createTime", "create_time"):
                with self.subTest(location=location, field=field):
                    event = self.notice()
                    source = event["data"] if location == "data" else event
                    source[field] = 1700000000123
                    one = self.wecom.extract_new_friend_notice(event, "10.0.0.1")["message_id"]
                    self.assertEqual(one, self.wecom.extract_new_friend_notice(event, "10.0.0.1")["message_id"])
                    self.assertNotEqual(one, first)
                    source[field] += 1
                    self.assertNotEqual(one, self.wecom.extract_new_friend_notice(event, "10.0.0.1")["message_id"])
        for field in ("server_id", "local_id"):
            with self.subTest(message_id=field):
                event = self.notice()
                event["data"][field] = "stable-notice-id"
                self.assertEqual(self.wecom.extract_new_friend_notice(event, "10.0.0.1")["message_id"],
                                 "stable-notice-id")

    def test_distinct_notice_times_store_once_each_but_only_trigger_one_flow(self):
        for timestamp in (1700000000123, 1700000000124):
            event = self.notice()
            event["data"]["send_time"] = timestamp
            for _ in range(2):
                self.assertEqual(self.main.process_callback(event, "10.0.0.1").status_code, 200)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages WHERE direction='system'")[0], 2)
        self.assertEqual(self.db.query_one("SELECT message_version FROM conversations")[0], 2)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_sessions")[0], 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox")[0], 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM message_dispatch")[0], 0)

    def test_notice_preserves_existing_pending_unread_name_and_customer_id(self):
        from types import SimpleNamespace
        from server import chat_api

        reply = {"type": 11041, "client": 3, "data": {
            "conversation_id": self.actual, "sender": self.peer, "sender_name": "真实客户",
            "receiver": self.own, "content": "问价格", "message_type": "text", "content_type": 0,
            "server_id": "real-customer-input", "is_self": False,
        }}
        self.main.process_callback(reply, "10.0.0.1")
        request = SimpleNamespace(app=self.main.app)
        before = chat_api.workspace_conversations("test", request)["conversations"][0]
        self.db.execute("UPDATE conversations SET suggestion_status='ready', suggestion='已有建议'")
        event = self.notice()
        event["data"].update(sender=self.own, sender_name="错误客户名", is_self=False)
        self.main.process_callback(event, "10.0.0.1")
        after = chat_api.workspace_conversations("test", request)["conversations"][0]
        for field in ("name", "peerId", "unread", "rawUnread", "pending"):
            self.assertEqual(after[field], before[field], field)
        self.assertEqual((after["name"], after["peerId"], after["unread"], after["pending"]),
                         ("真实客户", self.peer, 1, True))
        self.assertEqual(after["suggestion"]["text"], "已有建议")
        self.assertEqual(after["suggestion"]["status"], "ready")
        self.assertEqual(after["messageVersion"], before["messageVersion"] + 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_inputs")[0], 0)
        outbound = {"type": 11041, "client": 3, "data": {
            "conversation_id": self.actual, "sender": self.own, "receiver": self.peer,
            "content": "已回复", "message_type": "text", "server_id": "agent-reply", "is_self": True,
        }}
        self.main.process_callback(outbound, "10.0.0.1")
        event["data"]["send_time"] = 1700000000123
        self.main.process_callback(event, "10.0.0.1")
        answered = chat_api.workspace_conversations("test", request)["conversations"][0]
        self.assertEqual((answered["unread"], answered["pending"]), (0, False))
        self.assertEqual(answered["peerId"], self.peer)

    def test_notice_and_flow_share_reentrant_transaction_and_rollback_together(self):
        with patch("server.wecom.store_new_friend_notice", side_effect=RuntimeError("模拟通知存储失败")):
            with self.assertRaisesRegex(RuntimeError, "模拟通知存储失败"):
                self.main.process_callback(self.notice(), "10.0.0.1")
        for table in ("conversations", "messages", "new_friend_sessions", "new_friend_table_outbox"):
            self.assertEqual(self.db.query_one(f"SELECT COUNT(*) FROM {table}")[0], 0, table)
        with self.db.transaction():
            self.assertEqual(self.main.process_callback(self.notice(), "10.0.0.1").status_code, 200)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages")[0], 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_sessions")[0], 1)

    def test_notice_is_saved_even_if_flow_hook_does_not_consume_it(self):
        with patch("server.new_friend_flow.on_system_event", return_value=False) as hook:
            for _ in range(2):
                self.assertEqual(self.main.process_callback(self.notice(), "10.0.0.1").status_code, 200)
        self.assertEqual(hook.call_count, 2)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages WHERE direction='system'")[0], 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM message_dispatch")[0], 0)

    def test_partial_notice_and_other_system_events_keep_existing_behavior(self):
        partial = self.notice()
        partial["data"].update(content="客户说：你已添加了我，现在可以开始聊天了。", server_id="quoted-notice",
                                sender=self.peer, message_type="text")
        self.assertIsNone(self.wecom.extract_new_friend_notice(partial, "10.0.0.1"))
        self.main.process_callback(partial, "10.0.0.1")
        receipt = self.notice()
        receipt["type"] = 11200
        receipt["data"]["server_id"] = "read-receipt"
        self.assertIsNone(self.wecom.extract_new_friend_notice(receipt, "10.0.0.1"))
        self.main.process_callback(receipt, "10.0.0.1")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages")[0], 1)
        self.assertEqual(self.db.query_one("SELECT direction FROM messages")[0], "in")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_sessions")[0], 0)

    def test_merging_temporary_account_preserves_fixed_members(self):
        settings = json.loads(self.db.query_one("SELECT settings FROM workspaces WHERE id=1")[0])
        members = [{"userId": "2000000000000002", "name": "同事"}]
        settings["newFriendMembers"] = {"91": members}
        with self.db.transaction() as connection:
            connection.execute("UPDATE workspaces SET settings=? WHERE id=1", (json.dumps(settings),))
            connection.execute("INSERT INTO nodes VALUES ('10.0.0.2','',1,1)")
            connection.execute(
                "INSERT INTO accounts(id,node_ip,client_id,logged_in,created_at,updated_at) "
                "VALUES(91,'10.0.0.2',4,0,1,1)")
            connection.execute("INSERT INTO workspace_accounts VALUES(91,1,1)")
            self.wecom.merge_temporary_account(connection, 91, 90)
        saved = json.loads(self.db.query_one("SELECT settings FROM workspaces WHERE id=1")[0])
        self.assertEqual(saved["newFriendMembers"], {"90": members})

    def test_removing_account_clears_only_its_group_member_selection(self):
        from types import SimpleNamespace
        from server import api

        request = SimpleNamespace(app=self.main.app)
        api.set_workspace_accounts(1, api.WorkspaceMembers(accountIds=[]), request)
        saved = json.loads(self.db.query_one("SELECT settings FROM workspaces WHERE id=1")[0])
        self.assertEqual(saved["newFriendMembers"], {})
        self.assertTrue(saved["settingNewFriend"])