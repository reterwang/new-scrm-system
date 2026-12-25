"""新好友流程的临时 SQLite 回归；所有模型、微灵和建群操作均为离线替身。"""
import copy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch


class NewFriendFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = TemporaryDirectory(prefix="qimu-new-friend-")
        cls.environment = patch.dict(os.environ, {
            "QIMU_DATA_DIR": str(Path(cls.root.name) / "runtime"),
            "QIMU_DEPLOY_DIR": str(Path(cls.root.name) / "deploy"),
            "QIMU_INSTANCE_ID": "",
        })
        cls.environment.start()
        from server import new_friend_flow, new_friend_sync, runtime_paths
        from server.db import Database
        from server.new_friend_groups import GroupNotReady, GroupOutcomeUnknown
        cls.flow, cls.sync, cls.runtime, cls.Database = new_friend_flow, new_friend_sync, runtime_paths, Database
        cls.GroupNotReady, cls.GroupOutcomeUnknown = GroupNotReady, GroupOutcomeUnknown
        cls.paths = patch.multiple(runtime_paths, DATA_DIR=Path(cls.root.name) / "runtime",
                                   DEPLOY_DIR=Path(cls.root.name) / "deploy", _active_initializer=None)
        cls.paths.start()

    @classmethod
    def tearDownClass(cls):
        cls.paths.stop()
        cls.environment.stop()
        cls.root.cleanup()

    def setUp(self):
        self.temp = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(self.temp.cleanup)
        self.network = patch("urllib.request.urlopen", side_effect=AssertionError("不允许真实网络请求"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.socket = patch("socket.create_connection", side_effect=AssertionError("不允许真实网络连接"))
        self.socket.start()
        self.addCleanup(self.socket.stop)
        self.now = 1900000000.0
        self.clock = patch.object(self.flow.time, "time", side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.db = self.Database(Path(self.temp.name) / "app.db")
        self.db.initialize(Path(__file__).resolve().parents[1] / "server/schema.sql")
        with self.db.connection() as connection:
            connection.executescript(self.flow.SCHEMA + self.sync.SCHEMA)
        self.own, self.peer, self.fixed = "1000000000000001", "3000000000000003", "2000000000000002"
        self.actual = f"S:{self.own}_{self.peer}"
        self.url = f"https://example.feishu.cn/base/{self.sync.BASE_TOKEN}?table={self.sync.TABLE_ID}"
        self.settings = {
            "settingNewFriend": True, "newFriendAsset": 13,
            "newFriendMembers": {"90": [{"userId": self.fixed, "name": "固定同事"}]},
            "newFriendTableId": 11, "newFriendTableBot": 12, "newFriendTableUrl": self.url,
        }
        with self.db.transaction() as connection:
            connection.execute("INSERT INTO nodes VALUES ('10.0.0.1','',1,1)")
            connection.execute("INSERT INTO nodes VALUES ('10.0.0.2','',1,1)")
            connection.execute(
                "INSERT INTO accounts(id,node_ip,client_id,user_id,username,http_port,logged_in,created_at,updated_at) "
                "VALUES (90,'10.0.0.1',3,?,'客服',18160,1,1,1)", (self.own,))
            connection.execute("INSERT INTO workspaces(id,name,slug,settings,created_at) VALUES(1,'测试组','test',?,1)",
                               (json.dumps(self.settings),))
            connection.execute("INSERT INTO workspaces(id,name,slug,settings,created_at) VALUES(2,'其他组','other',?,1)",
                               (json.dumps(self.settings),))
            connection.execute("INSERT INTO workspace_accounts VALUES (90,1,1)")
            connection.execute("INSERT INTO assets(id,kind,name,config,created_at) VALUES(11,'table','客户表',?,1)",
                               (json.dumps({"url": self.url}),))
            connection.execute("INSERT INTO assets(id,kind,name,config,created_at) VALUES(12,'feishu','机器人',?,1)",
                               (json.dumps({"appId": "cli_offline"}),))
        self.sent, self.group_calls, self.model_calls, self.group_sent = [], [], [], []
        self.message_counter = 0

    def event(self):
        # 微灵原始回调顶层只有 type/client/data；source 不是启动条件。
        return {"type": 11041, "client": 3, "data": {
            "conversation_id": self.actual, "conversation_type": "private", "sender": self.peer,
            "receiver": self.own, "is_self": False, "account_wxid": self.own,
            "content": "我通过了你的联系人验证请求，现在我们可以开始聊天了",
            "sender_name": "测试客户", "server_id": "notice-1",
        }}

    def open(self):
        self.assertTrue(self.flow.on_system_event(self.db, self.event(), 90))
        row = self.session()
        self.assertIsNotNone(row)
        return row

    def session(self):
        row = self.db.query_one("SELECT * FROM new_friend_sessions WHERE account_id=90")
        return dict(row) if row else None

    def input(self, content="想买 iPhone 15", *, kind="text", **changes):
        row = self.session()
        self.message_counter += 1
        message = {"account_id": 90, "conversation_id": row["conversation_id"],
                   "wecom_conversation_id": self.actual, "message_id": f"in-{self.message_counter}",
                   "sender_id": self.peer, "sender_name": "测试客户", "direction": "in",
                   "conversation_type": "private", "message_type": kind, "content": content}
        message.update(changes)
        self.flow.on_new_message(self.db, message)
        return message

    def model(self, intent="A", *, refusal=False, attitude="unknown", has_finding_demand=None,
              demand=None, reason="客户明确表达"):
        classification = {"intent": intent, "stop_contact": False, "is_refusal": refusal,
                          "group_attitude": attitude, "reason": reason, "concern": "",
                          "demand": {field: "" for field in self.flow.DEMAND_FIELDS}}
        classification["demand"].update(demand or {})
        if has_finding_demand is not None:
            classification["has_finding_demand"] = has_finding_demand
        def call(prompt, data, stage):
            self.assertFalse(getattr(self.runtime._activity_local, "depth", 0), "模型等待不得占活动锁")
            self.model_calls.append((prompt, copy.deepcopy(data), stage))
            if stage == "generation":
                return {"reply": "收到，我帮您安排。"}
            return copy.deepcopy(classification)
        return call

    def send(self, account, target, content):
        self.assertGreater(getattr(self.runtime._activity_local, "depth", 0), 0)
        if target.startswith("R:"):
            self.group_sent.append((dict(account), target, content))
            return
        self.assertEqual(target, self.actual)
        self.assertNotEqual(target, self.session()["conversation_id"])
        self.sent.append((dict(account), target, content))

    def group(self, account, peer, target, members, before_create=None):
        self.assertGreater(getattr(self.runtime._activity_local, "depth", 0), 0)
        self.assertEqual((peer, target), (self.peer, self.actual))
        self.assertEqual(members, self.settings["newFriendMembers"]["90"])
        request = {"member_ids": [self.own, peer, self.fixed], "invited_member_ids": [peer, self.fixed]}
        if before_create:
            before_create(request)
        self.group_calls.append((dict(account), request))
        return {"group_id": "R:offline-group", "confirmed": True, "member_ids": request["member_ids"]}

    def process(self, *, model=None, send=None, group=None):
        return self.flow.process_once(self.db, model=model or self.model(), send=send or self.send,
                                      create_group=group or self.group)

    def set_settings(self, **changes):
        self.settings.update(changes)
        self.db.execute("UPDATE workspaces SET settings=? WHERE id=1", (json.dumps(self.settings),))

    def test_notice_accepts_raw_callback_without_source(self):
        event = self.event()
        self.assertEqual(set(event), {"type", "client", "data"})
        self.assertTrue(self.flow.on_system_event(self.db, event, 90))
        row = self.session()
        self.assertEqual((row["account_id"], row["peer_id"], row["status"]), (90, self.peer, "pending_open"))
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox")[0], 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages")[0], 0)

    def test_notice_ignores_optional_source_value(self):
        for source in ("notice", "message", None):
            with self.subTest(source=source):
                event = self.event()
                event["source"] = source
                self.assertTrue(self.flow.on_system_event(self.db, event, 90))
                row = self.session()
                self.assertIsNotNone(row)
                self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
                self.now += 1

    def test_notice_does_not_use_system_sender_receiver_or_direction(self):
        for sender, receiver, is_self in (("system", "system-receiver", False),
                                          (self.peer, self.own, True), ("", "", None)):
            with self.subTest(sender=sender, receiver=receiver, is_self=is_self):
                event = self.event()
                event["data"].update(sender=sender, receiver=receiver, is_self=is_self,
                                     content="你已添加了测试客户，现在可以开始聊天了")
                self.assertTrue(self.flow.on_system_event(self.db, event, 90))
                row = self.session()
                self.assertEqual((row["account_id"], row["peer_id"], row["status"]),
                                 (90, self.peer, "pending_open"))
                self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages")[0], 0)
                self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
                self.now += 1

    def test_notice_requires_type_full_text_and_unique_stable_identity(self):
        for mutate in (lambda event: event.update(type=11042),
                       lambda event: event["data"].update(content="客户说：我通过了你的联系人验证请求，现在我们可以开始聊天了")):
            event = self.event()
            mutate(event)
            self.assertFalse(self.flow.on_system_event(self.db, event, 90))
        for data in ({"account_wxid": "other-account"},
                     {"conversation_id": self.actual + ";S:" + self.own + "_999"},
                     {"conversation_id": self.actual + ";" + self.actual}):
            event = self.event()
            event["data"].update(data)
            self.assertTrue(self.flow.on_system_event(self.db, event, 90))
            self.assertIsNone(self.session())
        self.db.execute("UPDATE accounts SET user_id=NULL WHERE id=90")
        self.assertTrue(self.flow.on_system_event(self.db, self.event(), 90))
        self.assertIsNone(self.session())
        self.db.execute("UPDATE accounts SET user_id=? WHERE id=90", (self.own,))
        self.set_settings(settingNewFriend=False)
        self.assertTrue(self.flow.on_system_event(self.db, self.event(), 90))
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM conversations")[0], 0)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages")[0], 0)

    def test_group_notice_text_still_follows_existing_group_pipeline(self):
        from server import wecom
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.set_settings(settingNewFriend=enabled)
                event = self.event()
                event["data"].update(conversation_id="R:group", conversation_type="group", content_type=0,
                                     content="你已添加了测试客户，现在可以开始聊天了")
                self.assertFalse(self.flow.on_system_event(self.db, event, 90))
                message = wecom.extract_message(event, "10.0.0.1")
                self.assertIsNotNone(message)
                self.assertEqual((message["conversation_id"], message["conversation_type"], message["content"]),
                                 ("R:group", "group", event["data"]["content"]))
                self.assertIsNone(self.session())
                self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox")[0], 0)

    def test_non_private_notice_text_is_not_consumed(self):
        self.set_settings(settingNewFriend=False)
        for actual, kind in (("R:group", "private"), ("conv_internal", "private"), ("PS:other", "private"),
                             ("", "private"), (self.actual, "group")):
            with self.subTest(actual=actual, kind=kind):
                event = self.event()
                event["data"].update(conversation_id=actual, conversation_type=kind)
                self.assertFalse(self.flow.on_system_event(self.db, event, 90))
        self.assertIsNone(self.session())

    def test_notice_flow_conversation_and_contact_outbox_share_outer_transaction(self):
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.db.transaction():
                row = self.open()
                self.assertTrue(row["conversation_id"].startswith("conv_"))
                self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox")[0], 1)
                raise RuntimeError("rollback")
        for table in ("conversations", "new_friend_sessions", "new_friend_table_outbox"):
            self.assertEqual(self.db.query_one(f"SELECT COUNT(*) FROM {table}")[0], 0)
        self.open()
        self.flow.on_system_event(self.db, self.event(), 90)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox")[0], 1)
        config = json.loads(self.session()["config_json"])
        self.assertTrue(set(self.flow.DEFAULTS).isdisjoint(config))
        self.assertEqual((config["newFriendTableId"], config["newFriendTableBot"]), (11, 12))

    def test_legacy_options_do_not_override_the_fixed_flow(self):
        legacy = {
            "newFriendFirstMessage": "旧首条", "newFriendFollowupMinutes": 1, "newFriendD2WaitMinutes": 2,
            "newFriendIntentPrompt": "旧分类", "newFriendReplyPrompt": "旧生成",
            "newFriendBranchReferences": {"D2": "旧分支"}, "newFriendModel": "旧模型",
        }
        self.set_settings(**legacy)
        self.open()
        config = json.loads(self.session()["config_json"])
        self.assertTrue(set(legacy).isdisjoint(config))
        # 已登记的旧会话也不能从配置快照覆盖固定剧本。
        config.update(legacy, first_message="旧首条", followup_minutes=1, d2_wait_minutes=2,
                      intent_prompt="旧分类", reply_prompt="旧生成", branch_references={"D2": "旧分支"})
        self.db.execute("UPDATE new_friend_sessions SET config_json=?", (json.dumps(config),))
        self.now += 15
        self.process()
        self.assertEqual(self.sent[0][2], self.flow.DEFAULTS["first_message"])
        self.assertEqual(self.session()["due_at"], self.now + 120 * 60)
        self.input("暂时不需要")
        self.now += 15
        self.process(model=self.model("D2", refusal=True))
        self.assertEqual(self.model_calls[0][0], self.flow.DEFAULTS["intent_prompt"])
        self.assertEqual(self.model_calls[1][0], self.flow.DEFAULTS["reply_prompt"])
        self.assertEqual(self.model_calls[1][1]["branch_reference"], self.flow.DEFAULTS["branch_references"]["D2"])
        self.assertEqual(self.session()["due_at"], self.now + 120 * 60)
        self.now += 2 * 60
        self.assertFalse(self.process())

    def test_model_is_fixed_even_with_a_legacy_override(self):
        with patch("server.assets_api.load_ai_asset", return_value=("https://ai.invalid", "offline-key")), \
                patch("server.sku.normalizer.ChatCompletionClient") as client:
            self.flow.completion_client(self.db, None, {"newFriendAsset": 13, "newFriendModel": "旧模型"})
        self.assertEqual(client.call_args.args[:2], ("https://ai.invalid", self.flow.DEFAULT_MODEL))

    def test_fixed_opening_waits_15_seconds_and_is_recorded_with_message_version(self):
        row = self.open()
        self.now += 14
        self.assertFalse(self.process())
        self.now += 1
        self.assertTrue(self.process(model=Mock(side_effect=AssertionError("首条不应调用模型"))))
        self.assertEqual(self.sent[0][2], self.flow.DEFAULTS["first_message"])
        self.assertEqual(self.session()["status"], "awaiting_reply")
        self.assertEqual(self.session()["due_at"], self.now + 120 * 60)
        stored = self.db.query_one("SELECT * FROM messages WHERE direction='out'")
        self.assertEqual((stored["content"], stored["account_id"], stored["conversation_id"]),
                         (self.flow.DEFAULTS["first_message"], "90", row["conversation_id"]))
        self.assertEqual(self.db.query_one("SELECT message_version FROM conversations")[0], 1)

    def test_customer_first_combines_text_and_image_and_skips_opening(self):
        self.open()
        message = self.input("有 iPhone 15 吗")
        self.flow.on_new_message(self.db, message)
        self.now += 14
        self.input("", kind="image")
        self.now += 14
        self.assertFalse(self.process())
        self.now += 1
        self.process()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][2], "收到，我帮您安排。")
        self.assertEqual(len(self.group_calls), 1)
        self.assertEqual(self.model_calls[0][1]["latest_reply"],
                         "有 iPhone 15 吗\n[客户发送了图片，当前对话流程未读取图片内容]")
        self.assertEqual(self.model_calls[0][1]["first_message"], "")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_inputs")[0], 2)
        self.assertEqual(self.session()["status"], "completed")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox")[0], 2)

    def test_raw_inbound_text_without_message_type_reaches_model(self):
        from server import wecom
        row = self.open()
        event = self.event()
        event["data"].update(content_type=0, content="有 iPhone 15 吗", server_id="raw-text-1")
        self.assertNotIn("message_type", event["data"])
        message = wecom.extract_message(event, "10.0.0.1")
        self.assertEqual((message["event_type"], message["content_type"], message["message_type"]), (11041, 0, ""))
        message.update(account_id=90, conversation_id=row["conversation_id"], wecom_conversation_id=self.actual)
        with self.db.transaction():
            self.flow.on_new_message(self.db, message)
        self.assertEqual(self.db.query_one("SELECT content FROM new_friend_inputs")[0], "有 iPhone 15 吗")
        self.now += 15
        self.process()
        self.assertEqual(self.model_calls[0][1]["latest_reply"], "有 iPhone 15 吗")
        self.assertEqual(self.model_calls[0][1]["first_message"], "")
        self.assertEqual(self.session()["status"], "completed")

    def test_raw_inbound_images_use_exact_source_placeholder(self):
        from server import wecom
        self.open()
        placeholder = "[客户发送了图片，当前对话流程未读取图片内容]"
        for event_type, content_type in ((11041, 14), (11042, 0)):
            with self.subTest(event_type=event_type, content_type=content_type):
                event = self.event()
                event["type"] = event_type
                event["data"].update(content_type=content_type, content="", server_id=f"image-{event_type}")
                self.assertNotIn("message_type", event["data"])
                message = wecom.extract_message(event, "10.0.0.1")
                self.assertEqual(message["message_type"], "image")
                message.update(account_id=90, conversation_id=self.session()["conversation_id"],
                               wecom_conversation_id=self.actual)
                self.flow.on_new_message(self.db, message)
                # 类型标签缺失时也直接根据原始 event_type/content_type 识别图片。
                message.update(message_id=f"image-without-type-{event_type}", message_type="")
                self.flow.on_new_message(self.db, message)
        inputs = self.db.query_all("SELECT content FROM new_friend_inputs ORDER BY id")
        self.assertEqual([item["content"] for item in inputs], [placeholder] * 4)
        self.now += 15
        self.process()
        self.assertEqual(self.model_calls[0][1]["latest_reply"], "\n".join([placeholder] * 4))
        self.assertEqual(self.model_calls[0][1]["first_message"], "")
        self.assertEqual(self.session()["status"], "completed")

    def test_raw_voice_and_video_are_not_treated_as_text(self):
        self.open()
        for content_type in (16, 23):
            self.input("媒体描述", kind="", event_type=11041, content_type=content_type)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_inputs")[0], 0)

    def test_inbound_filter_and_dispatch_transaction_rollback(self):
        self.open()
        for changes in ({"direction": "out"}, {"sender_id": self.own}, {"message_type": "voice"},
                        {"wecom_conversation_id": "R:group"}, {"conversation_id": "wrong-internal"}, {"account_id": 91}):
            self.input(**changes)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_inputs")[0], 0)
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.db.transaction():
                self.input()
                raise RuntimeError("rollback")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_inputs")[0], 0)
        self.assertEqual(self.session()["revision"], 0)

    def test_a_b_c_d1_group_and_e_handoff_are_finite(self):
        self.set_settings(newFriendResultBot=12, newFriendResultChat="oc_results")
        for intent in ("A", "B", "C", "D1", "E"):
            with self.subTest(intent=intent):
                row = self.open()
                self.input()
                self.now += 15
                before = len(self.group_calls)
                self.process(model=self.model(intent))
                self.assertEqual(self.session()["status"], "completed")
                self.assertEqual(len(self.group_calls) - before, int(intent != "E"))
                self.assertFalse(self.process())
                notifications = self.db.query_all(
                    "SELECT outcome,status,bot_asset_id,chat_id,card_json FROM new_friend_result_notifications "
                    "WHERE session_key=? AND source_created_at=?", (row["session_key"], row["created_at"]))
                self.assertEqual(len(notifications), 1)
                self.assertEqual((notifications[0]["outcome"], notifications[0]["status"]),
                                 ("handoff" if intent == "E" else "group_created", "pending"))
                self.assertEqual((notifications[0]["bot_asset_id"], notifications[0]["chat_id"]), (12, "oc_results"))
                card = json.loads(notifications[0]["card_json"])
                self.assertEqual(card["header"]["title"]["content"], "需要客服处理" if intent == "E" else "拉群成功")
                record = self.flow.records(self.db, 1)["items"][0]
                self.assertEqual(record["result_notify_status"], "pending")
                self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
                self.assertEqual(self.db.query_one(
                    "SELECT status FROM new_friend_result_notifications WHERE session_key=? AND source_created_at=?",
                    (row["session_key"], row["created_at"]))[0], "cancelled")
                self.now += 1

    def test_condition_only_finding_demand_normalizes_e_for_action_writer_and_result(self):
        self.set_settings(newFriendResultBot=12, newFriendResultChat="oc_results",
                          newFriendGroupGreeting="欢迎进群，找货需求在群里沟通。")
        self.open()
        self.now += 15
        self.process()
        self.input("我要一斤小花靓")
        self.now += 15
        self.process(model=self.model(
            "E", has_finding_demand=True, demand={"condition": "小花靓"},
            reason="只识别成色，未提供机型内存预算时间，信息不足转E"))
        self.assertEqual(self.session()["status"], "completed")
        state = json.loads(self.session()["state_json"])
        self.assertEqual((state["last_intent"], state["last_action"]), ("A", "complete_group"))
        self.assertIn("不完整需求依然采购", state["last_classification"]["reason"])
        self.assertEqual(state["demand"], {field: "小花靓" if field == "condition" else ""
                                         for field in self.flow.DEMAND_FIELDS})
        self.assertEqual([item[2] for item in self.model_calls], ["classification", "generation"])
        writer = self.model_calls[1][1]
        self.assertEqual(writer["latest_reply"], "我要一斤小花靓")
        self.assertEqual(writer["classification"], state["last_classification"])
        self.assertEqual((writer["classification"]["intent"], writer["next_action"], writer["branch_reference"]),
                         ("A", "complete_group", self.flow.DEFAULTS["branch_references"]["A"]))
        self.assertEqual(len(self.group_calls), 1)
        self.assertEqual([item[1:] for item in self.group_sent],
                         [("R:offline-group", self.settings["newFriendGroupGreeting"])])
        effects = self.db.query_all("SELECT kind,status FROM new_friend_sends ORDER BY id")
        self.assertEqual([(item["kind"], item["status"]) for item in effects],
                         [("first", "sent"), ("reply", "sent"), ("create_group", "sent"), ("group_greeting", "sent")])
        notification = self.db.query_one("SELECT outcome,status,card_json FROM new_friend_result_notifications")
        self.assertEqual((notification["outcome"], notification["status"]), ("group_created", "pending"))
        self.assertEqual(json.loads(notification["card_json"])["header"]["title"]["content"], "拉群成功")
        self.assertEqual(self.flow.records(self.db, 1)["items"][0]["result_outcome"], "group_created")

    def test_after_sales_with_product_and_no_finding_demand_still_hands_off(self):
        self.open()
        self.input("我要投诉 iPhone 15")
        self.now += 15
        self.process(model=self.model("E", has_finding_demand=False, demand={"model": "iPhone 15"}))
        self.assertEqual(self.session()["status"], "completed")
        state = json.loads(self.session()["state_json"])
        self.assertEqual((state["last_intent"], state["last_action"]), ("E", "handoff"))
        writer = self.model_calls[1][1]
        self.assertEqual((writer["classification"]["intent"], writer["next_action"], writer["branch_reference"]),
                         ("E", "handoff", self.flow.DEFAULTS["branch_references"]["E"]))
        self.assertFalse(self.group_calls)
        self.assertFalse(self.group_sent)
        self.assertEqual(self.db.query_one("SELECT outcome FROM new_friend_result_notifications")[0], "handoff")

    def test_negative_finding_demand_keeps_first_refusal_waiting_in_d2(self):
        self.open()
        self.input("不要找货")
        self.now += 15
        self.process(model=self.model("D2", refusal=True, has_finding_demand=False))
        self.assertEqual((self.session()["status"], self.session()["phase"]), ("awaiting_d2", "d2_followup"))
        state = json.loads(self.session()["state_json"])
        self.assertEqual((state["last_intent"], state["last_action"], state["refusal_count"]), ("D2", "await_d2", 1))
        self.assertEqual(self.model_calls[1][1]["branch_reference"], self.flow.DEFAULTS["branch_references"]["D2"])
        self.assertFalse(self.group_calls)
        self.assertFalse(self.group_sent)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_result_notifications")[0], 0)

    def test_d2_finding_flag_does_not_reopen_a_on_unknown_followup(self):
        self.open()
        self.input("不要找货")
        self.now += 15
        self.process(model=self.model("D2", refusal=True, has_finding_demand=False))
        self.input("小花靓呢")
        self.now += 15
        self.process(model=self.model("E", has_finding_demand=True, demand={"condition": "小花靓"}))
        self.assertEqual(self.session()["status"], "completed")
        state = json.loads(self.session()["state_json"])
        self.assertEqual((state["last_intent"], state["last_action"]), ("E", "finish"))
        self.assertEqual(state["completion_reason"], "no_clear_agreement")
        self.assertEqual([item[2] for item in self.model_calls], ["classification", "generation", "classification"])
        self.assertFalse(self.group_calls)
        self.assertFalse(self.group_sent)
        self.assertEqual(self.db.query_one("SELECT outcome FROM new_friend_result_notifications")[0], "no_action")

    def test_d2_waits_once_then_agree_refuse_unknown_or_silence(self):
        self.set_settings(newFriendResultBot=12, newFriendResultChat="oc_results")
        for attitude in ("agree", "refuse", "unknown", "silence"):
            with self.subTest(attitude=attitude):
                row = self.open()
                self.input("暂时不用")
                self.now += 15
                self.process(model=self.model("D2", refusal=True))
                self.assertEqual((self.session()["status"], self.session()["phase"]), ("awaiting_d2", "d2_followup"))
                self.assertEqual(self.session()["due_at"], self.now + 120 * 60)
                self.assertEqual(self.db.query_one(
                    "SELECT COUNT(*) FROM new_friend_result_notifications WHERE session_key=? AND source_created_at=?",
                    (row["session_key"], row["created_at"]))[0], 0)
                before_groups, before_text = len(self.group_calls), len(self.sent)
                if attitude == "silence":
                    self.now += 120 * 60
                    self.process(model=Mock(side_effect=AssertionError("超时不调用模型")))
                else:
                    self.input("客户的下一次表态")
                    self.now += 15
                    self.process(model=self.model("D2", refusal=attitude == "refuse", attitude=attitude))
                self.assertEqual(self.session()["status"], "completed")
                self.assertEqual(len(self.group_calls) - before_groups, int(attitude in ("agree", "silence")))
                self.assertEqual(len(self.sent) - before_text, int(attitude == "agree"))
                notification = self.db.query_one(
                    "SELECT outcome,card_json FROM new_friend_result_notifications WHERE session_key=? AND source_created_at=?",
                    (row["session_key"], row["created_at"]))
                self.assertEqual(notification["outcome"], "group_created" if attitude in ("agree", "silence") else "no_action")
                reason = json.loads(self.session()["state_json"])["completion_reason"]
                self.assertEqual(reason, {"agree": "customer_agreed", "silence": "d2_timeout",
                                          "refuse": "repeated_refusal", "unknown": "no_clear_agreement"}[attitude])
                card = json.dumps(json.loads(notification["card_json"]), ensure_ascii=False)
                if attitude == "silence":
                    self.assertIn("等待超时未收到回复", card)
                    self.assertIn("拉群成功", card)
                elif attitude == "refuse":
                    self.assertIn("再次明确拒绝", card)
                elif attitude == "unknown":
                    self.assertIn("再次回复", card)
                self.input("再说一句也不重启")
                self.now += 7200
                self.assertFalse(self.process())
                self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
                self.now += 1

    def test_f_silence_uses_fixed_reference_without_model(self):
        self.open()
        self.now += 15
        self.process()
        self.now += 7199
        self.assertFalse(self.process())
        self.now += 1
        self.process(model=Mock(side_effect=AssertionError("F不得调用模型")))
        self.assertEqual(self.sent[-1][2], self.flow.DEFAULTS["branch_references"]["F"])
        self.assertEqual(len(self.group_calls), 1)
        self.assertEqual(json.loads(self.session()["state_json"])["last_intent"], "F")
        notification = self.db.query_one("SELECT outcome,status,card_json FROM new_friend_result_notifications")
        self.assertEqual((notification["outcome"], notification["status"]), ("group_created", "skipped"))
        self.assertIn("首条话术后等待超时", notification["card_json"])

    def test_result_registration_rolls_back_with_completion_and_retries_without_business_resend(self):
        self.set_settings(newFriendResultBot=12, newFriendResultChat="oc_results")
        self.open()
        self.input()
        self.now += 15
        enqueue = self.flow.new_friend_notify.enqueue
        def failing_enqueue(connection, *args):
            enqueue(connection, *args)
            raise RuntimeError("结果登记失败")
        with patch.object(self.flow.new_friend_notify, "enqueue", side_effect=failing_enqueue):
            self.process()
        self.assertEqual(self.session()["status"], "delivering")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_result_notifications")[0], 0)
        self.assertEqual(len(self.group_calls), 1)
        self.assertEqual(len(self.group_sent), 1)
        self.now += 30
        self.process(model=Mock(side_effect=AssertionError("不得重复生成回复")),
                     send=Mock(side_effect=AssertionError("不得重复发送")),
                     group=Mock(side_effect=AssertionError("不得重复建群")))
        self.assertEqual(self.session()["status"], "completed")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_result_notifications")[0], 1)

    def test_notification_sending_blocks_clear_but_failure_does_not_repeat_business(self):
        self.set_settings(newFriendResultBot=12, newFriendResultChat="oc_results")
        row = self.open()
        self.input()
        self.now += 15
        self.process()
        self.db.execute("UPDATE new_friend_result_notifications SET status='sending'")
        self.assertFalse(self.flow.records(self.db, 1)["items"][0]["can_clear"])
        self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
        self.db.execute("UPDATE new_friend_result_notifications SET status='failed',error='通知失败'")
        item = self.flow.records(self.db, 1)["items"][0]
        self.assertEqual((item["status"], item["result_notify_status"], item["result_notify_error"]),
                         ("completed", "failed", "通知失败"))
        self.assertFalse(self.process())
        self.assertEqual(len(self.group_calls), 1)
        self.assertEqual(len(self.group_sent), 1)

    def test_new_input_or_recovery_discards_late_model_result(self):
        for invalidation in ("input", "recover"):
            with self.subTest(invalidation=invalidation):
                row = self.open()
                self.input("第一条")
                self.now += 15
                original = self.model("A")
                def delayed(prompt, data, stage):
                    value = original(prompt, data, stage)
                    if stage == "classification":
                        if invalidation == "input":
                            self.input("新增消息")
                        else:
                            self.flow.recover(self.db)
                    return value
                count = len(self.sent)
                self.process(model=delayed)
                self.assertEqual(len(self.sent), count)
                self.assertEqual(self.session()["status"], "pending_open")
                self.assertIsNone(self.session()["owner"])
                self.now += 15
                self.process(model=self.model("E"))
                self.assertEqual(self.session()["status"], "completed")
                self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
                self.now += 1

    def test_disabled_or_moved_workspace_stops_pending_flow(self):
        for change in ("disabled", "moved"):
            with self.subTest(change=change):
                row = self.open()
                if change == "disabled":
                    self.set_settings(settingNewFriend=False)
                else:
                    self.db.execute("UPDATE workspace_accounts SET workspace_id=2 WHERE account_id=90")
                self.now += 15
                self.process()
                self.assertEqual(self.session()["status"], "cancelled")
                self.assertFalse(self.sent)
                self.assertEqual(self.db.query_one("SELECT status FROM new_friend_table_outbox ORDER BY id DESC")[0], "pending")
                self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
                self.set_settings(settingNewFriend=True)
                self.db.execute("UPDATE workspace_accounts SET workspace_id=1 WHERE account_id=90")
                self.now += 1

    def test_disabled_flow_keeps_contact_sync_pending_and_reenable_resumes(self):
        self.open()
        self.set_settings(settingNewFriend=False)
        self.now += 15
        self.process()
        self.assertEqual(self.session()["status"], "cancelled")
        task = self.db.query_one("SELECT * FROM new_friend_table_outbox")
        self.assertEqual(task["status"], "pending")
        existing = {"record_id": "recOffline", "fields": json.loads(task["fields_json"])}
        with patch.object(self.sync.NewFriendTableClient, "find", return_value=existing) as find:
            self.assertTrue(self.sync.process_once(self.db, {"asset:12": "offline"}, now=self.now, nickname_lookup=lambda account, peer: ""))
            find.assert_not_called()
            self.assertEqual(self.db.query_one("SELECT status FROM new_friend_table_outbox")[0], "pending")
            self.set_settings(settingNewFriend=True)
            self.now += 30
            self.assertTrue(self.sync.process_once(self.db, {"asset:12": "offline"}, now=self.now, nickname_lookup=lambda account, peer: ""))
            find.assert_called_once_with(self.peer)
        task = self.db.query_one("SELECT status,record_id FROM new_friend_table_outbox")
        self.assertEqual((task["status"], task["record_id"]), ("synced", "recOffline"))
        self.assertFalse(self.sent)
        self.assertFalse(self.group_calls)

    def test_each_effect_reads_latest_account_location(self):
        self.open()
        self.input()
        self.now += 15
        def moved_send(account, target, content):
            self.send(account, target, content)
            self.db.execute("UPDATE accounts SET node_ip='10.0.0.2',client_id=7,http_port=19160 WHERE id=90")
        self.process(send=moved_send)
        self.assertEqual(self.sent[0][0]["node_ip"], "10.0.0.1")
        self.assertEqual((self.group_calls[0][0]["node_ip"], self.group_calls[0][0]["client_id"],
                          self.group_calls[0][0]["http_port"]), ("10.0.0.2", 7, 19160))

    def test_new_message_before_group_cancels_unsent_group(self):
        for moment in ("after_text", "before_request"):
            with self.subTest(moment=moment):
                row = self.open()
                self.input()
                self.now += 15
                def text(account, target, content):
                    self.send(account, target, content)
                    if moment == "after_text":
                        self.input("不要拉群")
                def group(account, peer, target, members, before_create=None):
                    self.input("不要拉群")
                    return self.group(account, peer, target, members, before_create)
                self.process(send=text, group=group)
                self.assertEqual(self.session()["status"], "cancelled")
                self.assertFalse(self.group_calls)
                self.assertEqual(self.db.query_one("SELECT status FROM new_friend_table_outbox ORDER BY id DESC")[0], "pending")
                self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_sends WHERE status='sending'")[0], 0)
                self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
                self.now += 1

    def test_group_not_ready_defers_only_group_and_uses_current_members(self):
        self.open()
        self.input()
        self.now += 15
        def unavailable(account, peer, target, members, before_create=None):
            self.assertEqual(members, [{"userId": self.fixed, "name": "固定同事"}])
            raise self.GroupNotReady("group_members_invalid", "旧同事已失效，尚未发出")
        self.process(group=unavailable)
        self.assertEqual(self.session()["status"], "delivering")
        self.assertIsNone(self.session()["owner"])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sends WHERE kind='create_group'")[0], "pending")
        replacement = [{"userId": "new-member", "name": "新同事"}]
        self.set_settings(newFriendMembers={"90": replacement})
        self.now += 60
        def updated(account, peer, target, members, before_create=None):
            self.assertEqual(members, replacement)
            request = {"member_ids": [self.own, peer, "new-member"]}
            before_create(request)
            return {"group_id": "R:updated", "confirmed": True, "member_ids": request["member_ids"]}
        self.process(group=updated, model=Mock(side_effect=AssertionError("不应重跑模型")))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.session()["status"], "completed")
        request = json.loads(self.db.query_one("SELECT request_json FROM new_friend_sends WHERE kind='create_group'")[0])
        self.assertIn("new-member", request["member_ids"])
        self.assertNotIn(self.fixed, request["member_ids"])

    def test_members_changed_during_group_preparation_do_not_submit_old_selection(self):
        self.open()
        self.input()
        self.now += 15
        replacement = [{"userId": "new-member", "name": "新同事"}]
        submitted = []
        def changed(account, peer, target, members, before_create=None):
            self.assertEqual(members, [{"userId": self.fixed, "name": "固定同事"}])
            self.set_settings(newFriendMembers={"90": replacement})
            before_create({"member_ids": [self.own, peer, self.fixed]})
            submitted.append(members)
        self.process(group=changed)
        self.assertFalse(submitted)
        self.assertEqual(self.session()["status"], "delivering")
        self.assertIsNone(self.session()["owner"])
        group_send = self.db.query_one("SELECT status,request_json FROM new_friend_sends WHERE kind='create_group'")
        self.assertEqual(group_send["status"], "pending")
        self.assertIsNone(group_send["request_json"])
        self.now += 60
        def updated(account, peer, target, members, before_create=None):
            self.assertEqual(members, replacement)
            request = {"member_ids": [self.own, peer, "new-member"]}
            before_create(request)
            submitted.append(members)
            return {"group_id": "R:current", "confirmed": True, "member_ids": request["member_ids"]}
        self.process(group=updated, model=Mock(side_effect=AssertionError("不应重跑模型")))
        self.assertEqual(submitted, [replacement])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.session()["status"], "completed")

    def test_location_changed_during_group_preparation_waits_without_submitting(self):
        self.open()
        self.input()
        self.now += 15
        submitted = []
        def moving(account, peer, target, members, before_create=None):
            self.db.execute("UPDATE accounts SET node_ip='10.0.0.2',client_id=7 WHERE id=90")
            before_create({"member_ids": [self.own, peer, self.fixed]})
            submitted.append(True)
        self.process(group=moving)
        self.assertFalse(submitted)
        self.assertEqual(self.session()["status"], "delivering")
        self.assertIsNone(self.session()["owner"])
        self.now += 60
        self.process()
        self.assertEqual(self.session()["status"], "completed")
        self.assertEqual(len(self.sent), 1)

    def test_group_greeting_targets_new_group_and_is_not_private_model_history(self):
        self.set_settings(newFriendGroupGreeting="欢迎进群，行情和找货在这里沟通。")
        self.open()
        self.input()
        self.now += 15
        self.process()
        self.assertEqual(len(self.group_calls), 1)
        self.assertEqual(self.group_sent[0][1:], ("R:offline-group", self.settings["newFriendGroupGreeting"]))
        self.assertEqual(self.session()["status"], "completed")
        greeting = self.db.query_one("SELECT * FROM new_friend_sends WHERE kind='group_greeting'")
        self.assertEqual(greeting["status"], "sent")
        message = self.db.query_one(
            "SELECT m.*,c.wecom_conversation_id FROM messages m JOIN conversations c "
            "ON c.conversation_id=m.conversation_id WHERE m.conversation_type='group'")
        self.assertEqual((message["content"], message["wecom_conversation_id"], message["account_id"]),
                         (self.settings["newFriendGroupGreeting"], "R:offline-group", "90"))
        self.assertNotEqual(message["conversation_id"], self.session()["conversation_id"])
        history = json.loads(self.session()["state_json"])["history"]
        self.assertNotIn(self.settings["newFriendGroupGreeting"], [item["content"] for item in history])
        item = self.flow.records(self.db, 1)["items"][0]
        self.assertEqual((item["group_status"], item["greeting_status"], item["greeting_target"]),
                         ("sent", "sent", "R:offline-group"))
        self.set_settings(newFriendGroupGreeting="后来修改的招呼")
        self.assertFalse(self.process())
        self.assertEqual(len(self.group_sent), 1)

    def test_restart_between_group_and_greeting_only_resumes_frozen_greeting(self):
        self.set_settings(newFriendGroupGreeting="建群时保存的招呼")
        self.open()
        self.input()
        self.now += 15
        original = self.flow.NewFriendStore._before_send
        class Crash(BaseException):
            pass
        def before_send(store, row):
            if self.db.query_one("SELECT 1 FROM new_friend_sends WHERE kind='group_greeting'"):
                raise Crash()
            return original(store, row)
        with patch.object(self.flow.NewFriendStore, "_before_send", new=before_send):
            with self.assertRaises(Crash):
                self.process()
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sends WHERE kind='create_group'")[0], "sent")
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sends WHERE kind='group_greeting'")[0], "pending")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox WHERE event_seq=2")[0], 1)
        self.assertFalse(self.group_sent)
        self.set_settings(newFriendGroupGreeting="重启后改了的招呼")
        self.flow.recover(self.db)
        self.process(model=Mock(side_effect=AssertionError("不应重新生成话术")),
                     group=Mock(side_effect=AssertionError("不应重复建群")))
        self.assertEqual(self.group_sent[0][1:], ("R:offline-group", "建群时保存的招呼"))
        self.assertEqual(self.session()["status"], "completed")

    def test_unknown_group_greeting_keeps_group_and_does_not_resend(self):
        from server import wecom
        self.open()
        self.input()
        self.now += 15
        def response(node, client, target, text, **kwargs):
            return {"code": 200, "data": {"error_code": 7 if target.startswith("R:") else 0}}
        with patch.object(wecom, "send_text", side_effect=response) as send:
            self.flow.process_once(self.db, model=self.model(), create_group=self.group)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.session()["status"], "unknown")
        item = self.flow.records(self.db, 1)["items"][0]
        self.assertEqual((item["group_status"], item["greeting_status"], item["group_id"]),
                         ("sent", "unknown", "R:offline-group"))
        self.assertTrue(item["requires_review"])
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox WHERE event_seq=2")[0], 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages WHERE conversation_type='group'")[0], 0)
        self.flow.recover(self.db)
        self.now += 10000
        self.assertFalse(self.process())
        self.assertEqual(len(self.group_calls), 1)

    def test_crashed_group_greeting_is_not_sent_again_after_recovery(self):
        self.open()
        self.input()
        self.now += 15
        class Crash(BaseException):
            pass
        def send(account, target, text):
            if target.startswith("R:"):
                raise Crash()
            self.send(account, target, text)
        with self.assertRaises(Crash):
            self.process(send=send)
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sends WHERE kind='group_greeting'")[0], "sending")
        self.flow.recover(self.db)
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sends WHERE kind='create_group'")[0], "sent")
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sends WHERE kind='group_greeting'")[0], "unknown")
        self.assertFalse(self.process())
        self.assertEqual(len(self.group_calls), 1)

    def test_empty_greeting_waits_before_group_and_new_setting_is_used(self):
        self.set_settings(newFriendGroupGreeting=" ")
        self.open()
        self.input()
        self.now += 15
        self.process()
        self.assertFalse(self.group_calls)
        self.assertIn("填写入群招呼语", self.session()["error"])
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sends WHERE kind='create_group'")[0], "pending")
        self.set_settings(newFriendGroupGreeting="补好的招呼")
        self.now += 60
        self.process(model=Mock(side_effect=AssertionError("不应重发私聊或生成话术")))
        self.assertEqual(self.group_sent[0][2], "补好的招呼")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.group_calls), 1)

    def test_changed_greeting_during_group_preparation_prevents_old_request(self):
        self.set_settings(newFriendGroupGreeting="原招呼")
        self.open()
        self.input()
        self.now += 15
        def group(account, peer, target, members, before_create=None):
            self.set_settings(newFriendGroupGreeting="新招呼")
            return self.group(account, peer, target, members, before_create)
        self.process(group=group)
        self.assertFalse(self.group_calls)
        self.assertIn("入群招呼语已改变", self.session()["error"])
        self.now += 60
        self.process()
        self.assertEqual(self.group_sent[0][2], "新招呼")
        self.assertEqual(len(self.group_calls), 1)

    def test_default_text_send_error_code_stops_before_group(self):
        from server import wecom
        self.open()
        self.input()
        self.now += 15
        response = {"code": 200, "data": {"error_code": 7}}
        with patch.object(wecom, "send_text", return_value=response) as send, \
                patch("server.api.record_sent") as record:
            self.assertTrue(self.flow.process_once(self.db, model=self.model(), create_group=self.group))
            send.assert_called_once()
            record.assert_not_called()
        self.assertEqual(self.session()["status"], "unknown")
        self.assertIn("7", self.session()["error"])
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sends WHERE kind='reply'")[0], "unknown")
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sends WHERE kind='create_group'")[0], "pending")
        self.assertFalse(self.group_calls)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM new_friend_table_outbox WHERE event_seq=2")[0], 0)
        self.now += 10000
        self.assertFalse(self.process())

    def test_unknown_group_result_is_preserved_and_enqueued_without_resend(self):
        self.open()
        self.input()
        self.now += 15
        uncertain = {"group_id": "R:uncertain", "confirmed": False, "member_ids": [self.own]}
        def unknown(account, peer, target, members, before_create=None):
            before_create({"member_ids": [self.own, peer, self.fixed]})
            raise self.GroupOutcomeUnknown(uncertain)
        self.process(group=unknown)
        self.assertEqual(self.session()["status"], "unknown")
        stored = self.db.query_one("SELECT status,result_json FROM new_friend_sends WHERE kind='create_group'")
        self.assertEqual(stored["status"], "unknown")
        self.assertEqual(json.loads(stored["result_json"]), uncertain)
        group_sync = self.db.query_one("SELECT * FROM new_friend_table_outbox WHERE event_seq=2")
        self.assertEqual(json.loads(group_sync["fields_json"])["群id"], "R:uncertain")
        item = self.flow.records(self.db, 1)["items"][0]
        self.assertEqual((item["group_id"], item["group_status"], item["sync_stage"]), ("R:uncertain", "unknown", "group"))
        self.now += 10000
        self.assertFalse(self.process())
        self.assertEqual(len(self.sent), 1)

    def test_crashed_send_recovers_as_unknown_but_unsent_plan_resumes(self):
        row = self.open()
        self.now += 15
        class Crash(BaseException):
            pass
        with self.assertRaises(Crash):
            self.process(send=Mock(side_effect=Crash()))
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sends")[0], "sending")
        self.flow.recover(self.db)
        self.assertEqual(self.session()["status"], "unknown")
        self.assertFalse(self.process())
        self.assertTrue(self.flow.records(self.db, 1)["items"][0]["requires_review"])
        self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
        self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"], reviewed=True))
        self.now += 1
        self.open()
        self.now += 15
        store = self.flow.NewFriendStore(self.db)
        claim = store.claim()
        self.assertTrue(store.plan(claim, json.loads(claim["state_json"]), "opening", [("first", "持久首条")]))
        self.flow.recover(self.db)
        self.process()
        self.assertEqual(self.sent[-1][2], "持久首条")
        self.assertEqual(self.session()["status"], "awaiting_reply")

    def test_records_and_clear_are_workspace_and_run_scoped_and_keep_chat(self):
        row = self.open()
        self.now += 15
        self.process()
        listing = self.flow.records(self.db, 1, limit=1)
        item = listing["items"][0]
        self.assertEqual((listing["total"], listing["limit"], listing["offset"]), (1, 1, 0))
        self.assertEqual(item["customer_name"], "测试客户")
        self.assertFalse(item["requires_review"])
        self.assertEqual(self.flow.records(self.db, 2)["total"], 0)
        self.assertFalse(self.flow.clear_record(self.db, 2, row["session_key"], row["created_at"]))
        self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"] - 1))
        self.db.execute("UPDATE new_friend_table_outbox SET status='processing',claim_token='busy'")
        self.assertFalse(self.flow.records(self.db, 1)["items"][0]["can_clear"])
        self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
        self.db.execute("UPDATE new_friend_table_outbox SET status='waiting_confirmation',claim_token=''")
        self.assertTrue(self.flow.records(self.db, 1)["items"][0]["requires_review"])
        self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
        self.assertIsNotNone(self.session())
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_table_outbox")[0], "waiting_confirmation")
        self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"], reviewed=True))
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages")[0], 1)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM conversations")[0], 1)
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_table_outbox")[0], "cancelled")
        self.now += 1
        fresh = self.open()
        self.assertFalse(self.flow.records(self.db, 1)["items"][0]["requires_review"])
        self.assertFalse(self.flow.clear_record(self.db, 1, fresh["session_key"], row["created_at"], reviewed=True))
        task = self.db.query_one("SELECT fields_json FROM new_friend_table_outbox WHERE source_created_at=?", (fresh["created_at"],))
        existing = {"record_id": "recReviewed", "fields": json.loads(task["fields_json"])}
        with patch.object(self.sync.NewFriendTableClient, "find", return_value=existing) as find:
            self.assertTrue(self.sync.process_once(self.db, {"asset:12": "offline"}, now=self.now, nickname_lookup=lambda account, peer: ""))
            find.assert_called_once_with(self.peer)
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_table_outbox WHERE source_created_at=?",
                                           (fresh["created_at"],))[0], "synced")

    def test_requires_review_includes_group_unknown_and_any_outbox_in_current_run(self):
        row = self.open()
        self.assertFalse(self.flow.records(self.db, 1)["items"][0]["requires_review"])
        self.db.execute(
            "INSERT INTO new_friend_sends(session_key,kind,content,status,created_at) VALUES (?,'create_group','','unknown',?)",
            (row["session_key"], self.now))
        self.assertTrue(self.flow.records(self.db, 1)["items"][0]["requires_review"])
        self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
        self.db.execute("DELETE FROM new_friend_sends WHERE session_key=?", (row["session_key"],))
        with self.db.transaction() as connection:
            self.sync.enqueue_group(connection, row, {"group_id": "R:review"}, self.now)
            connection.execute("UPDATE new_friend_table_outbox SET status='synced' WHERE event_seq=2")
        for status in ("waiting_confirmation", "needs_review"):
            with self.subTest(status=status):
                self.db.execute("UPDATE new_friend_table_outbox SET status=? WHERE event_seq=1", (status,))
                item = self.flow.records(self.db, 1)["items"][0]
                self.assertEqual(item["sync_status"], "synced")
                self.assertTrue(item["requires_review"])
                self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
                self.assertIsNotNone(self.session())
        self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"], reviewed=True))
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_table_outbox WHERE event_seq=1")[0], "cancelled")
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_table_outbox WHERE event_seq=2")[0], "synced")

    def test_reviewed_clear_still_refuses_any_in_flight_task(self):
        row = self.open()
        self.db.execute("UPDATE new_friend_sessions SET status='unknown',owner='busy',lease_until=?", (self.now + 600,))
        self.assertTrue(self.flow.records(self.db, 1)["items"][0]["requires_review"])
        self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"], reviewed=True))
        self.db.execute("UPDATE new_friend_sessions SET owner=NULL,lease_until=NULL")
        self.db.execute(
            "INSERT INTO new_friend_sends(session_key,kind,content,status,created_at) VALUES (?,'reply','执行中','sending',?)",
            (row["session_key"], self.now))
        self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"], reviewed=True))
        self.db.execute("DELETE FROM new_friend_sends WHERE session_key=?", (row["session_key"],))
        for status, token in (("processing", "busy"), ("sending", ""), ("pending", "busy"),
                              ("waiting_confirmation", "busy")):
            with self.subTest(status=status, token=token):
                self.db.execute("UPDATE new_friend_table_outbox SET status=?,claim_token=?", (status, token))
                item = self.flow.records(self.db, 1)["items"][0]
                self.assertFalse(item["can_clear"])
                self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"], reviewed=True))
                self.assertIsNotNone(self.session())
                current = self.db.query_one("SELECT status,claim_token FROM new_friend_table_outbox")
                self.assertEqual((current["status"], current["claim_token"]), (status, token))

    def test_reviewed_clear_is_atomic_with_outer_transaction(self):
        row = self.open()
        self.db.execute("UPDATE new_friend_table_outbox SET status='needs_review'")
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.db.transaction():
                self.assertTrue(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"], reviewed=True))
                self.assertIsNone(self.session())
                self.assertEqual(self.db.query_one("SELECT status FROM new_friend_table_outbox")[0], "cancelled")
                raise RuntimeError("rollback")
        self.assertIsNotNone(self.session())
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_table_outbox")[0], "needs_review")

    def test_standby_cannot_claim_commit_recover_or_send(self):
        row = self.open()
        self.input()
        self.now += 15
        with patch.object(self.runtime, "backend_is_active", return_value=False), \
                patch.object(self.flow, "backend_is_active", return_value=False):
            self.assertFalse(self.process())
            self.flow.recover(self.db)
            self.assertFalse(self.flow.clear_record(self.db, 1, row["session_key"], row["created_at"]))
            self.assertEqual(self.session()["status"], "pending_open")
        self.assertFalse(self.sent)
        self.process()
        self.assertEqual(self.session()["status"], "completed")


if __name__ == "__main__":
    unittest.main()
