"""内部企微账号未读统计的隔离回归；不连接微灵或发送消息。"""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

# -I 会移除脚本和当前目录，明确只加入本项目的代码路径。
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI
from fastapi.testclient import TestClient

# wecom 导入时会解析本机名称；隔离测试不进行任何 DNS 查询。
with patch("socket.getaddrinfo", side_effect=OSError("隔离测试禁止 DNS 查询")):
    from server import chat_api, wecom
from server.db import Database


class InternalSenderUnreadTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="internal-sender-unread-")
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "test.sqlite3")
        self.db.initialize(ROOT / "server" / "schema.sql")
        with self.db.transaction() as connection:
            connection.execute("INSERT INTO nodes VALUES ('127.0.0.10','',1,1)")
            connection.executemany(
                "INSERT INTO accounts "
                "(id,node_ip,client_id,user_id,username,logged_in,created_at,updated_at) "
                "VALUES (?,'127.0.0.10',?,?,?, ?,1,1)",
                [
                    (10, 1, "self-account", "接收账号", 1),
                    (11, 2, "internal-same", "同组账号", 1),
                    (20, 3, "internal-other", "其他分组账号", 1),
                    (30, 4, "internal-offline", "离线账号", 0),
                    (40, -40, "internal-unbound", "未绑定微灵账号", 0),
                    (41, 5, "internal-nogroup", "未分组账号", 1),
                    (50, 6, None, "尚无企微ID的账号", 1),
                    (51, 7, "", "企微ID为空的账号", 1),
                ],
            )
            connection.executemany(
                "INSERT INTO workspaces(id,name,slug,settings,created_at) VALUES (?,?,?,'{}',1)",
                [(1, "测试分组", "test"), (2, "其他分组", "other")],
            )
            connection.executemany(
                "INSERT INTO workspace_accounts(account_id,workspace_id,created_at) VALUES (?,?,1)",
                [(10, 1), (11, 1), (20, 2), (30, 1), (50, 1)],
            )

        # 只运行内存中的 ASGI 应用，禁止任何意外的网络、名称查询和实际发送。
        for target in ("urllib.request.urlopen", "socket.create_connection"):
            self.enterContext(patch(target, side_effect=AssertionError("隔离测试禁止网络连接")))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("隔离测试禁止 DNS 查询")))
        self.enterContext(patch.object(wecom, "resolve_group_name"))
        self.enterContext(patch.object(wecom, "resolve_private_name"))
        app = FastAPI()
        app.state.db = self.db
        app.include_router(chat_api.router)
        # Windows 的事件循环先用 socketpair 建立内部唤醒通道；此后封锁所有 socket 连接。
        self.client = self.enterContext(TestClient(app))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("隔离测试禁止网络连接")))
        self.sequence = 0

    def receive(self, sender, *, conversation="R:test-group", account_id=10, direction="in"):
        """构造已解析的回调消息，真实入库，但不启动任何分发工作线程。"""
        self.sequence += 1
        stamp = 1_700_000_000 + self.sequence
        message = {
            "message_id": f"message-{self.sequence}",
            "conversation_id": conversation,
            "client_id": 1 if account_id == 10 else 6,
            "sender_id": sender,
            "sender_name": "测试发言者",
            "receiver_id": "self-account",
            "content": f"测试消息 {self.sequence}",
            "content_type": 0,
            "message_type": "text",
            "event_type": 11041,
            "conversation_type": "group" if conversation.startswith("R:") else "private",
            "direction": direction,
            "send_time": stamp,
            "raw_json": "{}",
            "room_name": "测试群",
        }
        with patch.object(wecom, "now_ts", return_value=stamp):
            self.assertTrue(wecom.store_message(self.db, message, account_id, "127.0.0.10"))
        return message

    def conversation(self, message):
        response = self.client.get("/api/workspace/test/conversations")
        self.assertEqual(response.status_code, 200)
        rows = {item["id"]: item for item in response.json()["conversations"]}
        self.assertIn(message["conversation_id"], rows)
        return rows[message["conversation_id"]]

    def assert_unread(self, message, unread, raw_unread, *, pending=True):
        row = self.conversation(message)
        self.assertEqual(row["pending"], pending)
        self.assertEqual((row["unread"], row["rawUnread"]), (unread, raw_unread))

    def test_group_internal_message_is_visible_and_pending_but_not_unread(self):
        message = self.receive("internal-same")
        response = self.client.get(f"/api/conversations/{message['conversation_id']}/messages")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [(item["from"], item["text"]) for item in response.json()["messages"]],
            [("in", message["content"])],
        )
        stored = self.db.query_one("SELECT sender_id,direction FROM messages WHERE id=?", (message["message_row_id"],))
        self.assertEqual(tuple(stored), ("internal-same", "in"))
        self.assert_unread(message, 0, 0)

    def test_internal_message_preserves_customer_unread_and_existing_pending_rules(self):
        customer = self.receive("customer-1")
        self.assert_unread(customer, 1, 1)
        internal = self.receive("internal-same")
        self.assertEqual(internal["conversation_id"], customer["conversation_id"])
        response = self.client.get(f"/api/conversations/{internal['conversation_id']}/messages")
        self.assertEqual([item["text"] for item in response.json()["messages"]],
                         [customer["content"], internal["content"]])
        self.assert_unread(internal, 1, 1)
        sent = self.receive("self-account", direction="out")
        self.assert_unread(sent, 0, 0, pending=False)

    def test_customer_message_remains_unread(self):
        customer = self.receive("customer-1")
        self.assert_unread(customer, 1, 1)

    def test_all_account_ids_match_exactly_and_empty_senders_are_not_excluded(self):
        cases = [
            ("self-account", 0),
            ("internal-same", 0),
            ("internal-other", 0),       # 其他分组
            ("internal-offline", 0),     # 未登录
            ("internal-unbound", 0),    # client_id 为负，未绑定微灵
            ("internal-nogroup", 0),    # 未加入任何分组
            ("internal-other-extra", 1),  # 不是精确匹配
            ("INTERNAL-OTHER", 1),       # 大小写不同
            ("unregistered-customer", 1),
            ("", 1),
            (None, 1),
        ]
        # 空 sender 可存在于历史数据中；直接入库以覆盖它，回调解析器本身会丢弃空 sender。
        for index, (sender, expected) in enumerate(cases):
            with self.subTest(sender=sender):
                message = self.receive(sender, conversation=f"R:case-{index}")
                self.assert_unread(message, expected, expected)

    def test_private_internal_message_is_not_unread(self):
        message = self.receive("internal-other", conversation="S:self-account_internal-other")
        response = self.client.get(f"/api/conversations/{message['conversation_id']}/messages")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["text"] for item in response.json()["messages"]], [message["content"]])
        self.assert_unread(message, 0, 0)

    def test_receiving_account_without_user_id_still_counts_unknown_sender(self):
        internal = self.receive("internal-other", account_id=50, conversation="R:unknown-owner")
        customer = self.receive("unregistered-customer", account_id=50, conversation="R:unknown-owner")
        self.assertEqual(internal["conversation_id"], customer["conversation_id"])
        self.assert_unread(customer, 1, 1)

    def test_hidden_group_keeps_raw_customer_unread_but_not_internal_unread(self):
        self.db.execute("UPDATE accounts SET hide_group_unread=1 WHERE id=10")
        internal = self.receive("internal-other", conversation="R:hidden-internal")
        customer = self.receive("customer-1", conversation="R:hidden-customer")
        self.assert_unread(customer, 0, 1)
        self.assert_unread(internal, 0, 0)

    def test_internal_and_customer_messages_register_the_same_dispatch_features(self):
        internal = self.receive("internal-same", conversation="R:dispatch-internal")
        customer = self.receive("customer-1", conversation="R:dispatch-customer")
        expected_features = {"ai", "sku", "notify", "join_guide", "new_friend"}
        for message in (internal, customer):
            with self.subTest(sender=message["sender_id"]):
                rows = self.db.query_all(
                    "SELECT feature,status,message_json FROM message_dispatch WHERE message_row_id=?",
                    (message["message_row_id"],),
                )
                self.assertEqual(len(rows), len(expected_features))
                self.assertEqual({row["feature"] for row in rows}, expected_features)
                for row in rows:
                    self.assertEqual(row["status"], "pending")
                    snapshot = json.loads(row["message_json"])
                    self.assertEqual(snapshot["sender_id"], message["sender_id"])
                    self.assertEqual(snapshot["conversation_id"], message["conversation_id"])
                    self.assertEqual(snapshot["direction"], "in")


if __name__ == "__main__":
    unittest.main()
