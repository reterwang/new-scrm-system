"""账号重登、换位置和命令端口恢复的隔离回归，不调用真实微灵。"""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


class AccountReconnectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = TemporaryDirectory(prefix="qimu-account-reconnect-")
        cls.environment = patch.dict(os.environ, {
            "QIMU_DATA_DIR": str(Path(cls.root.name) / "runtime"),
            "QIMU_DEPLOY_DIR": str(Path(cls.root.name) / "deploy"),
            "QIMU_INSTANCE_ID": "",
        })
        cls.environment.start()
        from server import main, wecom
        from server.db import Database
        cls.main, cls.wecom, cls.Database = main, wecom, Database

    @classmethod
    def tearDownClass(cls):
        cls.environment.stop()
        cls.root.cleanup()

    def setUp(self):
        self.temp = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(self.temp.cleanup)
        self.network = patch("urllib.request.urlopen", side_effect=AssertionError("真实网络调用不允许"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.db = self.Database(Path(self.temp.name) / "app.db")
        self.db.initialize(Path(__file__).resolve().parents[1] / "server/schema.sql")
        self.main.app.state.db = self.db
        self.uid = "1000000000000001"
        for ip in ("10.0.0.1", "10.0.0.2"):
            self.wecom.ensure_node(self.db, ip)
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT INTO accounts (id,node_ip,client_id,user_id,username,corp_name,http_port,"
                "hide_group_unread,logged_in,created_at,updated_at) "
                "VALUES (90,'10.0.0.1',3,?,'保留名称','企业',19065,1,0,1,1)", (self.uid,))
            connection.execute("INSERT INTO workspaces (id,name,slug,settings,created_at) VALUES (1,'分组','test','{}',1)")
            connection.execute("INSERT INTO workspace_accounts VALUES (90,1,1)")
            connection.execute(
                "INSERT INTO quick_inputs (id,owner_type,owner_id,content,images,sort_order) "
                "VALUES (1,'account',90,'快捷输入','[]',0)")
            connection.execute(
                "INSERT INTO conversations (conversation_id,wecom_conversation_id,account_id,conversation_type,"
                "display_name,last_read_at,created_at,updated_at) "
                "VALUES ('history','S:1000000000000001_3000000000000003','90','private','客户',123,1,1)")
            connection.execute(
                "INSERT INTO messages (id,message_id,conversation_id,account_id,sender_id,sender_name,"
                "direction,received_at,raw_json,created_at) "
                "VALUES (1,'m1','history','90','3000000000000003','客户','in',123,'{}',1)")

    def account(self):
        return dict(self.db.query_one("SELECT * FROM accounts WHERE id=90"))

    def response(self, user_id=None):
        return {"code": 200, "data": {
            "user_id": user_id or self.uid, "username": "保留名称", "corp_name": "企业",
        }}

    def valid_default(self, *args, **kwargs):
        if kwargs["http_port"] in (19065, 19066):
            raise self.wecom.WelingError("HTTP 401 on incorrect port")
        return self.response()

    def test_relogin_repairs_port_and_ignores_callback_port(self):
        with patch.object(self.wecom, "exec_command", side_effect=self.valid_default) as query, \
                patch.object(self.wecom, "extract_message", return_value=None):
            self.main.store_callback({"client": 3, "type": 11052, "data": {
                "http_port": 19065, "httpPort": 19066, "account_wxid": self.uid,
            }}, "10.0.0.1")
        self.assertEqual([call.kwargs["http_port"] for call in query.call_args_list], [19065, 18160])
        self.assertEqual((self.account()["http_port"], self.account()["logged_in"]), (18160, 1))
        with patch.object(self.wecom, "exec_command", side_effect=AssertionError("重复回调应复用成功验证")):
            self.assertEqual(self.wecom.ensure_account(self.db, "10.0.0.1", 3), 90)

    def test_new_ip_and_client_preserve_account_history_and_settings(self):
        with patch.object(self.wecom, "exec_command", return_value=self.response()):
            self.assertEqual(self.wecom.ensure_account(self.db, "10.0.0.2", 7), 90)
            self.assertEqual(self.wecom.ensure_account(self.db, "10.0.0.2", 8), 90)
        row = self.account()
        self.assertEqual((row["node_ip"], row["client_id"], row["http_port"]), ("10.0.0.2", 8, 18160))
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM accounts WHERE user_id=?", (self.uid,))[0], 1)
        self.assertEqual(tuple(self.db.query_one("SELECT account_id,last_read_at FROM conversations")), ("90", 123))
        self.assertEqual(tuple(self.db.query_one("SELECT id,account_id FROM messages")), (1, "90"))
        self.assertEqual(self.db.query_one("SELECT workspace_id FROM workspace_accounts WHERE account_id=90")[0], 1)
        self.assertEqual(self.db.query_one("SELECT owner_id,content FROM quick_inputs")["content"], "快捷输入")
        self.assertEqual(row["hide_group_unread"], 1)
        self.assertEqual(self.db.query_all("PRAGMA foreign_key_check"), [])

    def test_periodic_check_repairs_port_without_relogin(self):
        self.db.execute("UPDATE accounts SET logged_in=1 WHERE id=90")
        with patch.object(self.wecom, "exec_command", side_effect=self.valid_default):
            self.assertEqual(self.wecom.check_account_login(self.db, self.account()), 1)
        self.assertEqual(self.account()["http_port"], 18160)

    def test_verified_custom_port_is_preserved(self):
        self.db.execute("UPDATE accounts SET http_port=18161 WHERE id=90")
        with patch.object(self.wecom, "exec_command", return_value=self.response()) as query:
            self.assertEqual(self.wecom.ensure_account(self.db, "10.0.0.1", 3), 90)
        self.assertEqual(query.call_count, 1)
        self.assertEqual(query.call_args.kwargs["http_port"], 18161)
        self.assertEqual(self.account()["http_port"], 18161)

    def test_failed_probes_mark_offline_and_keep_connection_configuration(self):
        self.db.execute("UPDATE accounts SET logged_in=1 WHERE id=90")
        before = self.account()
        with patch.object(self.wecom, "exec_command", side_effect=self.wecom.WelingError("timeout")):
            self.assertEqual(self.wecom.check_account_login(self.db, before), 0)
        after = self.account()
        self.assertEqual(after["logged_in"], 0)
        self.assertEqual({key: value for key, value in after.items() if key not in ("logged_in", "updated_at")},
                         {key: value for key, value in before.items() if key not in ("logged_in", "updated_at")})

    def test_client_reuse_keeps_old_history_separate(self):
        new_uid = "2000000000000002"
        self.db.execute("UPDATE accounts SET http_port=18160,logged_in=1 WHERE id=90")
        with patch.object(self.wecom, "exec_command", return_value=self.response()):
            self.wecom.ensure_account(self.db, "10.0.0.1", 3)
        with patch.object(self.wecom, "exec_command", return_value=self.response(new_uid)):
            new_id = self.wecom.ensure_account(self.db, "10.0.0.1", 3, reported_user_id=new_uid)
        self.assertNotEqual(new_id, 90)
        self.assertEqual(self.account()["user_id"], self.uid)
        self.assertEqual(self.account()["logged_in"], 0)
        self.assertLess(self.account()["client_id"], 0)
        self.assertEqual(tuple(self.db.query_one("SELECT user_id,client_id FROM accounts WHERE id=?", (new_id,))), (new_uid, 3))
        self.assertEqual(self.db.query_one("SELECT account_id FROM messages")[0], "90")
        self.assertEqual(self.db.query_one("SELECT account_id FROM workspace_accounts")[0], 90)

    def test_stale_probe_cannot_overwrite_new_connection(self):
        def moved(*args, **kwargs):
            if kwargs["http_port"] == 19065:
                raise self.wecom.WelingError("old port failed")
            self.db.execute("UPDATE accounts SET node_ip='10.0.0.2',client_id=9,http_port=18161 WHERE id=90")
            return self.response()
        with patch.object(self.wecom, "exec_command", side_effect=moved):
            self.assertIsNone(self.wecom.check_account_login(self.db, self.account()))
        row = self.account()
        self.assertEqual((row["node_ip"], row["client_id"], row["http_port"]), ("10.0.0.2", 9, 18161))

    def test_concurrent_callbacks_share_verified_connection(self):
        with patch.object(self.wecom, "exec_command", side_effect=self.valid_default) as query:
            with ThreadPoolExecutor(max_workers=4) as pool:
                ids = list(pool.map(lambda _: self.wecom.ensure_account(self.db, "10.0.0.1", 3), range(4)))
        self.assertEqual(ids, [90] * 4)
        self.assertEqual(query.call_count, 2)


if __name__ == "__main__":
    unittest.main()
