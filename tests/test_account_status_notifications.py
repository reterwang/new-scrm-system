"""状态提醒配置、状态变化去重、按账号 @ 人和发送重试；飞书全部模拟。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class AccountStatusNotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = TemporaryDirectory(prefix="qimu-status-notifications-")
        cls.environment = patch.dict(os.environ, {
            "QIMU_DATA_DIR": str(Path(cls.root.name) / "runtime"),
            "QIMU_DEPLOY_DIR": str(Path(cls.root.name) / "deploy"), "QIMU_INSTANCE_ID": "",
        })
        cls.environment.start()
        from server import account_status_notifications, api, wecom
        from server.db import Database
        from server.feishu import FeishuBot, FeishuError
        cls.notifications, cls.api, cls.wecom = account_status_notifications, api, wecom
        cls.Database, cls.FeishuBot, cls.FeishuError = Database, FeishuBot, FeishuError

    @classmethod
    def tearDownClass(cls):
        cls.environment.stop()
        cls.root.cleanup()

    def setUp(self):
        self.temp = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(self.temp.cleanup)
        self.db = self.Database(Path(self.temp.name) / "app.db")
        self.db.initialize(Path(__file__).resolve().parents[1] / "server/schema.sql")
        self.now = 10000
        for module in (self.notifications, self.api, self.wecom):
            clock = patch.object(module, "now_ts", side_effect=lambda: self.now)
            clock.start()
            self.addCleanup(clock.stop)
        self.network = patch("urllib.request.urlopen", side_effect=AssertionError("禁止真实网络调用"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.bot = Mock()
        self.bot.send_text.return_value = "om_test"
        loader = patch.object(self.notifications, "load_feishu_bot", return_value=self.bot)
        loader.start()
        self.addCleanup(loader.stop)
        self.request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=self.db, secrets=Mock())))
        self.db.execute("INSERT INTO nodes VALUES ('10.0.0.1','test',1,1)")
        for account_id in (1, 2):
            self.db.execute("INSERT INTO accounts (id,node_ip,client_id,user_id,username,logged_in,last_message_received_at,created_at,updated_at) VALUES (?,'10.0.0.1',?,?,?,1,10000,1,1)",
                            (account_id, account_id, 'test-user-' + str(account_id), '测试账号' + str(account_id)))
        self.db.execute("INSERT INTO assets (id,kind,name,config,created_at) VALUES (1,'feishu','测试机器人','{}',1)")

    def configure(self, enabled=True, chat="oc_test", owners=None):
        body = self.notifications.ReminderSettings(enabled=enabled, botAssetId=1, chatId=chat, chatName="状态群",
                                                   owners=owners or {"1": "ou_one", "2": "ou_two"})
        return self.notifications.save_settings(body, self.request)

    def process(self):
        self.notifications.process_pending(self.db, self.request.app.state.secrets)

    def mark(self, account_id, online):
        self.api.mark_account_login_status(account_id, self.api.AccountLoginStatus(loggedIn=online), self.request)

    def test_disabled_default_and_enable_baseline_sends_no_existing_states(self):
        self.assertFalse(self.notifications.get_settings(self.request)["enabled"])
        self.db.execute("UPDATE accounts SET logged_in=0 WHERE id=2")
        self.configure()
        self.process()
        self.bot.send_text.assert_not_called()
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM account_status_state")[0], 2)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM account_status_alerts")[0], 0)

    def test_same_group_with_independent_people_and_no_repeat_on_poll(self):
        self.configure()
        self.mark(1, False)
        self.mark(2, False)
        self.process()
        self.process()
        calls = self.bot.send_text.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual([call.args[0] for call in calls], ["oc_test", "oc_test"])
        self.assertEqual([call.args[2] for call in calls], [["ou_one"], ["ou_two"]])
        self.assertTrue(all("登录 → 未登录" in call.args[1] for call in calls))
        self.assertNotEqual(calls[0].kwargs["uuid"], calls[1].kwargs["uuid"])
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM account_status_alerts WHERE status='sent'")[0], 2)

    def test_silence_manual_confirmation_and_callback_recovery_are_each_detected(self):
        self.configure()
        self.now += 3600
        self.process()
        self.assertEqual(self.bot.send_text.call_count, 2)
        self.mark(1, True)
        self.process()
        self.assertIn("一个小时未有消息 → 登录", self.bot.send_text.call_args.args[1])
        self.mark(1, False)
        self.wecom.record_message_received(self.db, 1)
        self.process()
        rows = self.db.query_all("SELECT from_status,to_status FROM account_status_alerts WHERE account_id=1 ORDER BY id")
        self.assertEqual([tuple(row) for row in rows], [("online", "silent"), ("silent", "online"), ("online", "offline"), ("offline", "online")])
        self.assertEqual(self.bot.send_text.call_count, 5)

    def test_restart_retry_reuses_request_id_and_disabling_cancels_pending(self):
        self.configure()
        self.mark(1, False)
        self.bot.send_text.side_effect = self.FeishuError("mock timeout")
        self.process()
        first = self.bot.send_text.call_args.kwargs["uuid"]
        self.now += 30
        self.notifications.recover(self.db)
        self.bot.send_text.side_effect = None
        self.process()
        self.assertEqual(self.bot.send_text.call_args.kwargs["uuid"], first)
        self.assertEqual(self.db.query_one("SELECT attempts FROM account_status_alerts")[0], 2)
        self.mark(2, False)
        self.configure(enabled=False)
        self.process()
        self.assertEqual(self.bot.send_text.call_count, 2)
        self.assertEqual(self.db.query_one("SELECT status FROM account_status_alerts WHERE account_id=2")[0], "cancelled")

    def test_settings_validation_and_shared_target_change_does_not_send_old_alerts(self):
        self.configure()
        self.mark(1, False)
        saved = self.configure(chat="oc_new")
        self.assertEqual(saved["chatId"], "oc_new")
        self.process()
        self.bot.send_text.assert_not_called()
        self.assertEqual(self.notifications.get_settings(self.request)["owners"]["2"], "ou_two")
        for change in ({"enabled": True}, {"enabled": True, "botAssetId": 1, "chatId": "bad"},
                       {"enabled": True, "botAssetId": 1, "chatId": "oc_test", "owners": {"999": "ou_test"}}):
            with self.subTest(change=change), self.assertRaises(self.notifications.HTTPException):
                self.notifications.save_settings(self.notifications.ReminderSettings(**change), self.request)

    def test_feishu_text_contains_correct_mention_and_retry_uuid(self):
        bot = self.FeishuBot("test-app", "test-secret")
        with patch.object(bot, "request", return_value={"message_id": "om_test"}) as request:
            self.assertEqual(bot.send_text("oc_group", "账号状态变更", ["ou_person"], uuid="test-request"), "om_test")
        payload = request.call_args.args[2]
        self.assertEqual(payload["receive_id"], "oc_group")
        self.assertEqual(payload["uuid"], "test-request")
        self.assertEqual(json.loads(payload["content"])["text"], '<at user_id="ou_person"></at> 账号状态变更')


if __name__ == "__main__":
    unittest.main()
