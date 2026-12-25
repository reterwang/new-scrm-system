"""账号三态、手动标记与消息恢复；不调用真实微灵或发送消息。"""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch


class AccountStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = TemporaryDirectory(prefix="qimu-account-status-")
        cls.environment = patch.dict(os.environ, {
            "QIMU_DATA_DIR": str(Path(cls.root.name) / "runtime"),
            "QIMU_DEPLOY_DIR": str(Path(cls.root.name) / "deploy"),
            "QIMU_INSTANCE_ID": "",
        })
        cls.environment.start()
        from server import api, main, wecom
        from server.db import Database
        cls.api, cls.main, cls.wecom, cls.Database = api, main, wecom, Database

    @classmethod
    def tearDownClass(cls):
        cls.environment.stop()
        cls.root.cleanup()

    def setUp(self):
        self.temp = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(self.temp.cleanup)
        self.db = self.Database(Path(self.temp.name) / "app.db")
        self.schema = Path(__file__).resolve().parents[1] / "server/schema.sql"
        self.db.initialize(self.schema)
        self.request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=self.db)))
        self.main.app.state.db = self.db
        self.now = 20000
        self.uid = "1000000000000001"
        self.network = patch("urllib.request.urlopen", side_effect=AssertionError("真实网络调用不允许"))
        self.network.start()
        self.addCleanup(self.network.stop)
        for module in (self.api, self.wecom):
            clock = patch.object(module, "now_ts", side_effect=lambda: self.now)
            clock.start()
            self.addCleanup(clock.stop)
        self.db.execute("INSERT INTO nodes (ip,name,created_at,last_seen_at) VALUES ('10.0.0.1','test',1,1)")
        self.db.execute(
            "INSERT INTO accounts (id,node_ip,client_id,user_id,username,corp_name,http_port,logged_in,"
            "last_message_received_at,created_at,updated_at) VALUES (90,'10.0.0.1',3,?,'测试','企业',18160,1,10000,1,1)",
            (self.uid,))

    def account(self):
        return dict(self.db.query_one("SELECT * FROM accounts WHERE id=90"))

    def status(self):
        return self.api.list_accounts(self.request)["items"][0]["loginStatus"]

    def mark(self, logged_in):
        self.api.mark_account_login_status(90, self.api.AccountLoginStatus(loggedIn=logged_in), self.request)

    def probe(self):
        return {"user_id": self.uid, "username": "测试", "corp_name": "企业"}, 18160

    def callback(self, self_sent=False, receipt=False):
        event = {"type": 11200 if receipt else 11041, "client": 3, "data": {
            "conversation_id": "S:1000000000000001_2000000000000002", "sender": self.uid if self_sent else "2000000000000002",
            "server_id": "test-message", "is_self": self_sent, "message_type": "read_receipt" if receipt else "text",
            "content": "[已读上报]" if receipt else "测试", "content_type": 2, "account_wxid": self.uid,
        }}
        with patch.object(self.wecom, "ensure_account", return_value=90), \
                patch.object(self.main.new_friend_flow, "on_system_event", return_value=False), \
                patch.object(self.wecom, "store_message", return_value=False):
            self.main.store_callback(event, "10.0.0.1")

    def test_idle_boundary_and_probe_does_not_reset_clock(self):
        self.db.execute("UPDATE accounts SET last_message_received_at=? WHERE id=90", (self.now - 3599,))
        self.assertEqual(self.status(), "online")
        with patch.object(self.wecom, "probe_account_connection", return_value=self.probe()):
            self.assertEqual(self.wecom.check_account_login(self.db, self.account()), 1)
        self.now += 1
        self.assertEqual(self.status(), "silent")
        self.assertEqual(self.account()["last_message_received_at"], 16401)

    def test_mark_login_restarts_one_hour_and_mark_offline_survives_successful_probe(self):
        self.assertEqual(self.status(), "silent")
        self.mark(True)
        self.assertEqual(self.status(), "online")
        self.assertEqual(self.account()["last_message_received_at"], 10000)
        self.now += 3600
        self.assertEqual(self.status(), "silent")
        self.mark(False)
        with patch.object(self.wecom, "probe_account_connection", return_value=self.probe()):
            self.assertEqual(self.wecom.check_account_login(self.db, self.account()), 0)
            self.wecom.save_account_info(self.db, 90, self.probe()[0], "10.0.0.1", 3, 18160)
        self.assertEqual(self.status(), "offline")

    def test_request_failure_overrides_manual_login(self):
        self.mark(True)
        with patch.object(self.wecom, "probe_account_connection", side_effect=self.wecom.WelingError("timeout")):
            self.assertEqual(self.wecom.check_account_login(self.db, self.account()), 0)
        self.assertEqual(self.status(), "offline")
        self.assertEqual(self.account()["http_port"], 18160)

    def test_inbound_and_outbound_callbacks_restore_login_even_if_message_is_duplicate(self):
        for self_sent in (False, True):
            with self.subTest(self_sent=self_sent):
                self.mark(False)
                self.callback(self_sent=self_sent)
                row = self.account()
                self.assertEqual(self.status(), "online")
                self.assertEqual(row["last_message_received_at"], self.now)
                self.assertIsNone(row["login_status_override"])
                self.assertIsNone(row["login_status_marked_at"])
                self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages")[0], 0)

    def test_receipt_does_not_restore_login_or_reset_clock(self):
        self.mark(False)
        before = self.account()
        self.callback(receipt=True)
        self.assertEqual(self.status(), "offline")
        self.assertEqual(self.account()["last_message_received_at"], before["last_message_received_at"])
        self.assertEqual(self.account()["login_status_override"], 0)

    def test_inflight_probe_cannot_overwrite_manual_mark_or_fresh_message(self):
        for new_message in (False, True):
            with self.subTest(new_message=new_message):
                self.db.execute("UPDATE accounts SET logged_in=1,login_status_override=NULL,last_message_received_at=10000 WHERE id=90")
                def reply(*args, **kwargs):
                    if new_message:
                        self.wecom.record_message_received(self.db, 90)
                    else:
                        self.mark(False)
                    return None, 18160
                with patch.object(self.wecom, "probe_account_connection", side_effect=reply):
                    self.assertIsNone(self.wecom.check_account_login(self.db, self.account()))
                self.assertEqual(self.status(), "online" if new_message else "offline")

    def test_migration_uses_chat_receive_time_and_preserves_existing_records(self):
        with self.db.connection() as connection:
            for column in ("login_status_override", "login_status_marked_at", "last_message_received_at"):
                connection.execute("ALTER TABLE accounts DROP COLUMN " + column)
            connection.execute("INSERT INTO conversations (conversation_id,wecom_conversation_id,account_id,created_at,updated_at) VALUES ('history','S:1000000000000001_2000000000000002','90',1,1)")
            for mid, event_type, received_at in (("chat", 11041, 15000), ("receipt", 11200, 19999), ("manual-send", None, 19999)):
                connection.execute("INSERT INTO messages (message_id,conversation_id,account_id,event_type,direction,received_at,created_at,raw_json) VALUES (?,'history','90',?,'in',?,?,'{}')", (mid, event_type, received_at, received_at))
        self.db.initialize(self.schema)
        self.assertEqual(self.account()["last_message_received_at"], 15000)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages")[0], 3)
        self.assertEqual(self.status(), "silent")
        with self.assertRaises(self.api.HTTPException) as error:
            self.api.mark_account_login_status(999, self.api.AccountLoginStatus(loggedIn=True), self.request)
        self.assertEqual(error.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
