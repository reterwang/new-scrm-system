"""私聊客户 ID 与导出的隔离回归，不连接微灵或发送消息。"""
import csv
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from server import chat_api
from server.db import Database


class PrivateContactsExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="qimu-private-contacts-")
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "app.db")
        self.db.initialize(Path(__file__).resolve().parents[1] / "server" / "schema.sql")
        self.self_id = "1688857202920708"
        self.peer = "1688857202920777"
        self.second_peer = "1688857202920888"
        self.formula_peer = "1688857202920999"
        self.unnamed_peer = "1688857202920111"
        self.ranked_peer = "1688857202920222"
        self.shared = "shared-link"
        with self.db.transaction() as connection:
            connection.execute("INSERT INTO nodes (ip,created_at,last_seen_at) VALUES ('127.0.0.10',1,1)")
            connection.execute(
                "INSERT INTO accounts (id,node_ip,client_id,user_id,username,created_at,updated_at) "
                "VALUES (10,'127.0.0.10',1,?,'客服账号',1,1)", (self.self_id,))
            connection.execute(
                "INSERT INTO accounts (id,node_ip,client_id,user_id,username,created_at,updated_at) "
                "VALUES (20,'127.0.0.10',2,'other-account','其他账号',1,1)")
            connection.execute("INSERT INTO workspaces (id,name,slug,settings,created_at) VALUES (1,'分组','test','{}',1)")
            connection.execute("INSERT INTO workspaces (id,name,slug,settings,created_at) VALUES (2,'其他分组','other','{}',1)")
            connection.execute("INSERT INTO workspace_accounts VALUES (10,1,1)")
            connection.execute("INSERT INTO workspace_accounts VALUES (20,2,1)")

        self.conversation("duplicate", f"S:{self.self_id}_{self.peer};S:{self.self_id}_another-link", "客户旧名", 10)
        self.message("duplicate", "m4", self.peer, "客户旧名", "in")
        self.conversation("multi", f"S:{self.self_id}_{self.shared};S:{self.self_id}_{self.peer}", "客户甲", 20)
        self.message("multi", "m1", self.peer, None, "in")
        self.message("multi", "m2", self.peer, "客户甲", "in")
        self.message("multi", "m3", self.self_id, "客服账号", "out")
        self.conversation("single", f"S:{self.self_id}_{self.second_peer}", "客户甲", 15)
        self.message("single", "single-in", self.second_peer, "客户甲", "in")
        self.conversation("formula", f"S:{self.self_id}_{self.formula_peer}", "=客户昵称", 14)
        self.message("formula", "m10", self.formula_peer, "旧昵称", "in")
        self.conversation("unnamed", f"S:{self.self_id}_shared-d;S:{self.self_id}_{self.unnamed_peer}", "无昵称", 14)
        self.message("unnamed", "m9", self.unnamed_peer, None, "in")
        self.conversation("ranked", f"S:{self.self_id}_{self.ranked_peer}", "无昵称", 12)
        self.message("ranked", "rank-a1", self.ranked_peer, "昵称A", "in")
        self.db.execute("UPDATE messages SET send_time=500 WHERE message_id='rank-a1'")
        self.message("ranked", "rank-b", self.ranked_peer, "昵称B", "in")
        self.db.execute("UPDATE messages SET send_time=500 WHERE message_id='rank-b'")
        self.message("ranked", "rank-a2", self.ranked_peer, "昵称A", "in")
        self.db.execute("UPDATE messages SET send_time=100 WHERE message_id='rank-a2'")
        self.conversation("unknown", f"S:{self.self_id}_shared-a;S:{self.self_id}_shared-b", "待确认客户", 13)
        self.conversation("conflict", f"S:{self.self_id}_shared-c;S:{self.self_id}_conflict-peer", "冲突客户", 12)
        self.message("conflict", "m5", "conflict-peer", None, "in")
        self.message("conflict", "m6", "shared-c", None, "in")
        self.conversation("mismatch", f"S:{self.self_id}_expected-peer", "不符客户", 11)
        self.message("mismatch", "m7", "another-peer", None, "in")
        self.conversation("self", f"S:{self.self_id}_{self.self_id}", "客服账号", 9)
        self.message("self", "self-in", self.self_id, "客服账号", "in")
        self.conversation("group", "R:test-group", "测试群", 8, kind="group")
        self.conversation("other", "S:other-account_other-peer", "其他分组客户", 7, account_id=20)
        self.message("other", "m8", "other-peer", "其他分组客户", "in", account_id=20)

        app = FastAPI()
        app.state.db = self.db
        app.include_router(chat_api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def conversation(self, cid, wecom_id, name, last_at, kind="private", account_id=10):
        self.db.execute(
            "INSERT INTO conversations (conversation_id,wecom_conversation_id,account_id,conversation_type,"
            "display_name,last_message_at,created_at,updated_at) VALUES (?,?,?,?,?,?,1,1)",
            (cid, wecom_id, str(account_id), kind, name, last_at))

    def message(self, cid, message_id, sender, name, direction, account_id=10):
        self.db.execute(
            "INSERT INTO messages (message_id,conversation_id,account_id,sender_id,sender_name,direction,"
            "received_at,raw_json,created_at) VALUES (?,?,?,?,?,?,1,'{}',1)",
            (message_id, cid, str(account_id), sender, name, direction))

    def test_workbench_returns_only_a_uniquely_confirmed_bare_id(self):
        response = self.client.get("/api/workspace/test/conversations")
        self.assertEqual(response.status_code, 200)
        conversations = {row["id"]: row for row in response.json()["conversations"]}
        self.assertEqual(conversations["multi"]["peerId"], self.peer)
        self.assertEqual(conversations["multi"]["peerIds"], [self.peer])
        self.assertEqual(conversations["duplicate"]["peerId"], self.peer)
        self.assertEqual(conversations["single"]["peerId"], self.second_peer)
        self.assertEqual(conversations["unnamed"]["peerId"], self.unnamed_peer)
        self.assertEqual(conversations["mismatch"]["peerId"], "another-peer")
        for cid in ("unknown", "conflict"):
            with self.subTest(conversation=cid):
                self.assertFalse(conversations[cid]["peerId"])
                self.assertEqual(conversations[cid]["peerIds"], [])
        self.assertEqual(conversations["self"]["peerId"], self.self_id)
        self.assertEqual(conversations["group"]["peerId"], "R:test-group")
        self.assertNotIn("other", conversations)

    def test_excel_preserves_ids_deduplicates_and_retains_unknowns(self):
        response = self.client.get("/api/accounts/10/private-contacts/export?workspaceSlug=test")
        self.assertEqual(response.status_code, 200)
        self.assertIn("spreadsheetml", response.headers["content-type"])
        self.assertEqual(response.headers["x-unresolved-count"], "2")
        workbook = load_workbook(io.BytesIO(response.content))
        sheet = workbook.active
        rows = list(sheet.iter_rows())
        self.assertEqual([cell.value for cell in rows[0]], ["昵称", "企微 ID", "类型"])
        self.assertEqual(sheet.max_column, 3)
        private_rows = [row for row in rows[1:] if row[2].value == "私聊"]
        group_rows = [row for row in rows[1:] if row[2].value == "群聊"]
        self.assertEqual([(row[0].value, row[1].value) for row in group_rows], [("测试群", "R:test-group")])
        ids = [row[1].value for row in private_rows if row[1].value is not None]
        self.assertCountEqual(ids, [self.peer, self.second_peer, self.formula_peer, self.unnamed_peer,
                                   self.ranked_peer, self.self_id, "another-peer"])
        for row in rows[1:]:
            if row[1].value is not None:
                self.assertEqual(row[1].data_type, "s")
                self.assertEqual(row[1].number_format, "@")
        peer_names = {row[1].value: row[0].value for row in rows[1:] if row[1].value is not None}
        self.assertEqual(peer_names[self.peer], "客户甲")
        self.assertEqual(peer_names[self.second_peer], "客户甲")
        self.assertEqual(peer_names[self.self_id], "客服账号")
        self.assertEqual(peer_names[self.ranked_peer], "昵称B")
        formula_name = next(row[0] for row in rows[1:] if row[1].value == self.formula_peer)
        self.assertEqual(formula_name.value, "=客户昵称")
        self.assertEqual(formula_name.data_type, "s")
        unknown_names = {row[0].value for row in rows[1:] if row[1].value is None}
        self.assertEqual(unknown_names, {"待确认客户", "冲突客户"})

    def test_excel_group_ids_names_and_account_scope(self):
        self.conversation("same-name-group", "R:another-group", "测试群", 30, kind="group")
        self.conversation("unnamed-group", "R:unnamed-group", "   ", 29, kind="group")
        self.conversation("formula-group", "R:formula-group", "=群名称", 28, kind="group")
        self.conversation("legacy-group", "R:legacy-group", "历史群", 27, kind="")
        self.conversation("other-group", "R:other-account-group", "其他账号群", 26, kind="group", account_id=20)
        self.conversation("other-shared-group", "R:test-group", "其他账号的群名", 25, kind="group", account_id=20)
        response = self.client.get("/api/accounts/10/private-contacts/export?workspaceSlug=test")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["x-unresolved-count"], "2")
        workbook = load_workbook(io.BytesIO(response.content))
        rows = list(workbook.active.iter_rows(min_row=2))
        groups = {row[1].value: row for row in rows if row[2].value == "群聊"}
        self.assertEqual(set(groups), {"R:test-group", "R:another-group", "R:unnamed-group", "R:formula-group", "R:legacy-group"})
        self.assertEqual(groups["R:test-group"][0].value, "测试群")
        self.assertEqual(groups["R:another-group"][0].value, "测试群")
        self.assertEqual(groups["R:unnamed-group"][0].value, "R:unnamed-group")
        self.assertEqual(groups["R:legacy-group"][0].value, "历史群")
        self.assertEqual(groups["R:formula-group"][0].value, "=群名称")
        self.assertEqual(groups["R:formula-group"][0].data_type, "s")
        self.assertTrue(all(row[1].data_type == "s" and row[1].number_format == "@" for row in groups.values()))

    def test_group_with_missing_or_invalid_id_is_retained_without_guessing(self):
        self.conversation("missing-group", "", "没有群ID", 30, kind="group")
        self.conversation("invalid-group", "S:not-a-group", "群ID格式错误", 29, kind="group")
        response = self.client.get("/api/accounts/10/private-contacts/export?workspaceSlug=test")
        self.assertEqual(response.headers["x-unresolved-count"], "4")
        workbook = load_workbook(io.BytesIO(response.content))
        rows = list(workbook.active.iter_rows(min_row=2, values_only=True))
        self.assertIn(("没有群ID", None, "群聊"), rows)
        self.assertIn(("群ID格式错误", None, "群聊"), rows)

    def test_existing_csv_and_workspace_access_remain_unchanged(self):
        response = self.client.get("/api/accounts/10/private-messages/export?workspaceSlug=test")
        self.assertEqual(response.status_code, 200)
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        self.assertIn("内部会话ID", rows[0])
        self.assertIn("企微会话ID", rows[0])
        self.assertTrue(any(row["企微会话ID"] == f"S:{self.self_id}_{self.shared};S:{self.self_id}_{self.peer}"
                            for row in rows))
        self.assertFalse(any(row["会话名称"] == "其他分组客户" for row in rows))
        self.assertFalse(any(row["企微会话ID"].startswith("R:") for row in rows))
        denied = self.client.get("/api/accounts/20/private-contacts/export?workspaceSlug=test")
        self.assertEqual(denied.status_code, 404)

    def test_repeated_messages_do_not_hide_conflicting_senders(self):
        with self.db.transaction() as connection:
            connection.executemany(
                "INSERT INTO messages (message_id,conversation_id,account_id,sender_id,sender_name,direction,"
                "received_at,raw_json,created_at) VALUES (?,?,?,?,'客户甲','in',1,'{}',1)",
                [(f"repeat-{index}", "multi", "10", self.peer) for index in range(300)])
        response = self.client.get("/api/workspace/test/conversations")
        conversations = {row["id"]: row for row in response.json()["conversations"]}
        self.assertEqual(conversations["multi"]["peerId"], self.peer)
        self.message("multi", "late-conflict", self.shared, "其他标识", "in")
        response = self.client.get("/api/workspace/test/conversations")
        conversations = {row["id"]: row for row in response.json()["conversations"]}
        self.assertFalse(conversations["multi"]["peerId"])

    def test_only_inbound_sender_ids_determine_customer_id(self):
        cases = [
            ("out-only", f"S:{self.self_id}_guessed-peer", None, ""),
            ("repeated-segments", f"S:{self.self_id}_guessed-peer;S:guessed-peer_{self.self_id}", None, ""),
            ("sender-outside-s", f"S:{self.self_id}_wrong-one;S:{self.self_id}_wrong-two", "actual_peer_123", "actual_peer_123"),
            ("legacy-reference", "legacy-private-reference", "actual_peer_456", "actual_peer_456"),
            ("outgoing-self", f"S:{self.self_id}_{self.self_id};S:{self.self_id}_{self.self_id}", None, ""),
        ]
        for cid, reference, sender, _ in cases:
            self.conversation(cid, reference, "无昵称", 40)
            self.message(cid, cid + "-out", self.self_id, "客服账号", "out")
            if sender:
                self.message(cid, cid + "-in", sender, "来自发送者的昵称", "in")
        conversations = {row["id"]: row for row in self.client.get("/api/workspace/test/conversations").json()["conversations"]}
        for cid, reference, _, expected in cases:
            with self.subTest(conversation=cid):
                self.assertEqual(conversations[cid]["peerId"], expected)
                self.assertEqual(conversations[cid]["peerIds"], [expected] if expected else [])
                self.assertEqual(self.db.query_one("SELECT wecom_conversation_id FROM conversations WHERE conversation_id=?", (cid,))[0], reference)
                if not expected:
                    self.assertEqual(conversations[cid]["name"], "未知客户")
        response = self.client.get("/api/accounts/10/private-contacts/export?workspaceSlug=test")
        workbook = load_workbook(io.BytesIO(response.content))
        exported = {row[1] for row in workbook.active.iter_rows(min_row=2, values_only=True)}
        self.assertIn("actual_peer_123", exported)
        self.assertIn("actual_peer_456", exported)
        self.assertNotIn("guessed-peer", exported)
        response = self.client.get("/api/accounts/10/private-messages/export?workspaceSlug=test")
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        for row in rows:
            if row["内部会话ID"] in {"out-only", "repeated-segments", "outgoing-self"}:
                self.assertEqual(row["会话名称"], "未知客户")
                self.assertEqual(row["发送者ID"], self.self_id)

    def test_workbench_and_both_exports_use_the_same_nickname(self):
        conversations = {row["id"]: row for row in self.client.get("/api/workspace/test/conversations").json()["conversations"]}
        response = self.client.get("/api/accounts/10/private-contacts/export?workspaceSlug=test")
        workbook = load_workbook(io.BytesIO(response.content))
        contacts = {row[1]: row[0] for row in workbook.active.iter_rows(min_row=2, values_only=True) if row[1]}
        response = self.client.get("/api/accounts/10/private-messages/export?workspaceSlug=test")
        rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
        for cid, expected in (("ranked", "昵称B"), ("formula", "=客户昵称"), ("multi", "客户甲")):
            with self.subTest(conversation=cid):
                self.assertEqual(conversations[cid]["name"], expected)
                self.assertEqual(contacts[conversations[cid]["peerId"]], expected)
                self.assertTrue(all(row["会话名称"] == chat_api.csv_cell(expected) for row in rows if row["内部会话ID"] == cid))

    def test_inbound_sender_is_authoritative_even_when_not_listed_in_s(self):
        self.db.execute("UPDATE conversations SET display_name='无昵称' WHERE conversation_id='mismatch'")
        self.db.execute("UPDATE messages SET sender_name='实际客户昵称' WHERE message_id='m7'")
        conversations = {row["id"]: row for row in self.client.get("/api/workspace/test/conversations").json()["conversations"]}
        self.assertEqual(conversations["mismatch"]["peerId"], "another-peer")
        self.assertEqual(conversations["mismatch"]["name"], "实际客户昵称")
        self.message("mismatch", "self-echo-in", self.self_id, "客服账号", "in")
        conversations = {row["id"]: row for row in self.client.get("/api/workspace/test/conversations").json()["conversations"]}
        self.assertEqual(conversations["mismatch"]["peerId"], "another-peer")
        self.message("mismatch", "other-sender-in", "third-peer", "另一发送者", "in")
        conversations = {row["id"]: row for row in self.client.get("/api/workspace/test/conversations").json()["conversations"]}
        self.assertEqual(conversations["mismatch"]["peerId"], "")
        self.assertEqual(conversations["mismatch"]["peerIds"], [])

    def test_exported_bare_id_matches_the_existing_send_target_format(self):
        from server.table_send import resolve_target
        target = resolve_target({"group_id": "target"}, {"target": self.peer}, {"user_id": self.self_id})
        self.assertEqual(target, f"S:{self.self_id}_{self.peer}")


if __name__ == "__main__":
    unittest.main()
