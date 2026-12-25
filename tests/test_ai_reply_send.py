"""AI 建议与最终发送的关联回归，使用隔离数据库和模拟微灵。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import ai_reply_usage as usage, ai_runtime, api, runtime_paths, wecom
from server.db import Database
from server.sendqueue import SendQueue


class AiReplySendTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="qimu-ai-send-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, value in (("DATA_DIR", self.root), ("DEPLOY_DIR", self.root / "deploy")):
            setting = patch.object(runtime_paths, name, value)
            setting.start()
            self.addCleanup(setting.stop)
        self.db = Database(self.root / "app.db")
        self.db.initialize(Path(__file__).resolve().parents[1] / "server/schema.sql")
        with self.db.transaction() as connection:
            connection.execute("INSERT INTO nodes VALUES ('127.0.0.10','',1,1)")
            connection.execute(
                "INSERT INTO accounts (id,node_ip,client_id,user_id,username,http_port,created_at,updated_at) "
                "VALUES (10,'127.0.0.10',1,'1688857000000001','客服',19065,1,1)")
            connection.execute(
                "INSERT INTO conversations (conversation_id,wecom_conversation_id,account_id,conversation_type,"
                "display_name,created_at,updated_at) VALUES ('c1','S:real-private','10','private','客户甲',1,1)")
        app = FastAPI()
        app.state.db = self.db
        app.state.send_queue = SendQueue()
        app.include_router(api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.network = patch("urllib.request.urlopen", side_effect=AssertionError("不允许真实网络调用"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.upload = patch.object(api, "UPLOAD_DIR", self.root)
        self.upload.start()
        self.addCleanup(self.upload.stop)

    def incoming(self, mid="m1", text="今天能发货吗？"):
        self.db.execute(
            "INSERT INTO messages (message_id,conversation_id,account_id,sender_id,sender_name,direction,"
            "message_type,content,send_time,received_at,raw_json,created_at) "
            "VALUES (?,'c1','10','1688857999999999','客户甲','in','text',?,1798073100,1798073100,'{}',1)",
            (mid, text))
        rid = usage.register(self.db, "c1", mid)
        self.db.execute(
            "UPDATE conversations SET suggestion_message_id=?,suggestion_status='pending' WHERE conversation_id='c1'", (mid,))
        return rid

    def suggestion(self, mid="m1", text="今天安排发出", images=None):
        rid = self.incoming(mid)
        request = ai_runtime.build_request(self.db, "c1", mid)
        usage.capture_request(self.db, "c1", mid, request, "http://runtime.invalid")
        result = {"trace_id": "trace-" + mid, "event_id": request["current_message"]["event_id"],
                  "reply": text, "final_action": "reply", "reply_images": [
                      {"url": "/image/" + name} for name in (images or [])]}
        usage.generated(self.db, "c1", mid, result, images or [])
        self.db.execute("UPDATE conversations SET suggestion_status='ready',suggestion=? WHERE conversation_id='c1'", (text,))
        return rid

    def send(self, rid="", text="今天安排发出", files=None, operation="send-1"):
        return self.client.post("/api/send/reply", json={
            "conversationId": "c1", "content": text, "files": files or [], "atUserIds": [],
            "suggestionId": rid, "operationId": operation,
        })

    def record(self, rid):
        return self.db.query_one("SELECT * FROM ai_reply_records WHERE record_id=?", (rid,))

    def test_original_reply_is_saved_and_success_is_idempotent(self):
        rid = self.suggestion()
        with patch.object(wecom, "send_text", return_value={"code": 0}) as send:
            first = self.send(rid)
            second = self.send(rid)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json()["messageIds"], second.json()["messageIds"])
        self.assertEqual(send.call_count, 1)
        send.assert_called_once_with("127.0.0.10", 1, "S:real-private", "今天安排发出", http_port=19065)
        row = self.record(rid)
        self.assertEqual(row["status"], "direct")
        self.assertEqual(row["original_text"], "今天安排发出")
        self.assertEqual(row["actual_text"], "今天安排发出")

    def test_edited_reply_keeps_original_and_final_text(self):
        rid = self.suggestion()
        usage.action(self.db, "c1", rid, "edit")
        with patch.object(wecom, "send_text", return_value={}):
            response = self.send(rid, "明天下午安排发出")
        self.assertEqual(response.status_code, 200, response.text)
        row = self.record(rid)
        self.assertEqual((row["status"], row["original_text"], row["actual_text"]),
                         ("modified", "今天安排发出", "明天下午安排发出"))

    def test_manual_reply_is_retained_for_unused_suggestion(self):
        rid = self.suggestion()
        with patch.object(wecom, "send_text", return_value={}):
            response = self.send(text="仓库暂时缺货")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((self.record(rid)["status"], self.record(rid)["actual_text"]), ("unused", "仓库暂时缺货"))

    def test_generation_failure_stays_not_generated_after_manual_reply(self):
        rid = self.incoming()
        usage.failed(self.db, "c1", "m1", "Runtime timeout")
        with patch.object(wecom, "send_text", return_value={}):
            response = self.send(text="我来帮您确认")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((self.record(rid)["status"], self.record(rid)["actual_text"]),
                         ("not_generated", "我来帮您确认"))

    def test_partial_image_failure_is_not_complete_adoption(self):
        (self.root / "reply.png").write_bytes(b"test-image")
        rid = self.suggestion(images=["reply.png"])
        with patch.object(wecom, "send_text", return_value={}) as text_send, \
                patch.object(wecom, "send_image", side_effect=wecom.WelingError("微灵返回失败：测试拒绝")):
            first = self.send(rid, files=["reply.png"])
            retry = self.send(rid, files=["reply.png"])
        self.assertEqual(first.status_code, 502, first.text)
        self.assertEqual(retry.status_code, 409, retry.text)
        self.assertEqual(text_send.call_count, 1)
        self.assertNotIn(self.record(rid)["status"], ("direct", "modified", "unused"))
        self.assertEqual(self.record(rid)["actual_text"], "今天安排发出")
        self.assertEqual(usage.operation(self.db, "send-1")["state"], "partial")

    def test_ambiguous_failure_does_not_retry_or_count_as_adopted(self):
        rid = self.suggestion()
        with patch.object(wecom, "send_text", side_effect=wecom.WelingError("无法连接微灵：timeout")) as send:
            first = self.send(rid)
            retry = self.send(rid)
        self.assertEqual(first.status_code, 502, first.text)
        self.assertEqual(retry.status_code, 409, retry.text)
        self.assertEqual(send.call_count, 1)
        self.assertNotIn(self.record(rid)["status"], ("direct", "modified", "unused"))

    def test_old_draft_is_attributed_to_old_suggestion(self):
        old = self.suggestion("m1", "第一条建议")
        usage.action(self.db, "c1", old, "fill")
        new = self.suggestion("m2", "第二条建议")
        with patch.object(wecom, "send_text", return_value={}):
            response = self.send(old, "第一条建议")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.record(old)["status"], "direct")
        self.assertNotEqual(self.record(new)["status"], "direct")
        self.assertEqual(self.db.query_one("SELECT suggestion_message_id FROM conversations")[0], "m2")

    def test_reusing_operation_for_changed_content_is_rejected(self):
        rid = self.suggestion()
        with patch.object(wecom, "send_text", return_value={}) as send:
            self.assertEqual(self.send(rid).status_code, 200)
            response = self.send(rid, "不同内容")
        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(send.call_count, 1)

    def test_deduplicated_channel_echo_keeps_real_id_without_duplicate_actual(self):
        rid = self.suggestion()
        with patch.object(wecom, "send_text", return_value={}):
            response = self.send(rid)
        self.assertEqual(response.status_code, 200, response.text)
        local = self.db.query_one("SELECT * FROM messages WHERE direction='out'")
        message = {"conversation_id": "S:real-private", "conversation_type": "private",
                   "client_id": 1, "sender_id": "1688857000000001", "sender_name": "客服",
                   "message_id": "real-server-message-1", "content": "今天安排发出", "message_type": "text",
                   "send_time": local["send_time"], "direction": "out"}
        self.assertFalse(wecom.store_message(self.db, message, 10, "127.0.0.10"))
        self.assertTrue(message["outbound_echo"])
        self.assertEqual(message["conversation_id"], "c1")
        usage.observe_outbound(self.db, message)
        usage.observe_outbound(self.db, message)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM messages WHERE direction='out'")[0], 1)
        self.assertEqual(self.record(rid)["actual_text"], "今天安排发出")
        part = self.db.query_one("SELECT * FROM ai_reply_outbound WHERE record_id=?", (rid,))
        self.assertEqual(part["echo_message_id"], "real-server-message-1")
        payloads = [json.loads(row["payload"]) for row in self.db.query_all(
            "SELECT payload FROM ai_reply_feedback_outbox WHERE record_id=?", (rid,))]
        echoes = [item for item in payloads if item["event_type"] == "channel_echo"]
        self.assertEqual(len(echoes), 1)
        self.assertEqual(echoes[0]["outbound_message_ids"], ["real-server-message-1"])
        self.assertEqual(echoes[0]["send_status"], "echo_confirmed")

    def test_runtime_scope_matches_generated_request(self):
        rid = self.suggestion()
        row = self.record(rid)
        scope = json.loads(row["runtime_scope"])
        self.assertEqual(scope["binding_id"], "qimu-1688857000000001")
        self.assertEqual(scope["account_id"], "1688857000000001")
        self.assertEqual(scope["conversation_id"], "S:real-private")
        self.assertEqual(row["runtime_url"], "http://runtime.invalid")


if __name__ == "__main__":
    unittest.main()
