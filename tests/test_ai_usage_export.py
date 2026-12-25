"""AI 建议 Excel 与精确记录动作回归；使用临时库，不启动生产服务或访问微灵。"""
import io
import json
from datetime import date, datetime, time, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from server import ai_reply_usage, chat_api
from server.db import Database


HEADERS = ["日期", "时间", "昵称", "企微（微灵）ID", "客户问题", "上下文", "推荐原文", "实际回复", "状态"]
PUBLIC_URL = "http://192.0.2.15:18300"
SOURCE_TIME = int(datetime(2026, 12, 23, 16, 7, 33, tzinfo=timezone.utc).timestamp())


class AIUsageExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="qimu-ai-usage-export-")
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "app.db")
        self.db.initialize(Path(__file__).resolve().parents[1] / "server" / "schema.sql")
        with self.db.transaction() as connection:
            connection.execute("INSERT INTO nodes (ip,created_at,last_seen_at) VALUES ('127.0.0.10',1,1)")
            connection.execute(
                "INSERT INTO accounts (id,node_ip,client_id,user_id,username,created_at,updated_at) "
                "VALUES (10,'127.0.0.10',1,'self-user','客服账号',1,1)")
            connection.execute(
                "INSERT INTO accounts (id,node_ip,client_id,user_id,username,created_at,updated_at) "
                "VALUES (20,'127.0.0.10',2,'other-user','其他账号',1,1)")
            connection.execute("INSERT INTO workspaces (id,name,slug,settings,created_at) VALUES (1,'分组','test','{}',1)")
            connection.execute("INSERT INTO workspaces (id,name,slug,settings,created_at) VALUES (2,'其他分组','other','{}',1)")
            connection.execute("INSERT INTO workspace_accounts VALUES (10,1,1)")
            connection.execute("INSERT INTO workspace_accounts VALUES (20,2,1)")
        self.conversation("conv-private", "m-new")
        self.conversation("conv-second", "m-second")
        self.conversation("conv-other", "m-new", account_id=20)
        app = FastAPI()
        app.state.db = self.db
        app.include_router(chat_api.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        network = patch("urllib.request.urlopen", side_effect=AssertionError("测试不允许真实网络请求"))
        network.start()
        self.addCleanup(network.stop)
        public_url = patch("server.main.local_base_url", return_value=PUBLIC_URL)
        public_url.start()
        self.addCleanup(public_url.stop)

    def conversation(self, cid, mid, account_id=10):
        self.db.execute(
            "INSERT INTO conversations (conversation_id,wecom_conversation_id,account_id,conversation_type,"
            "display_name,suggestion_status,suggestion,suggestion_message_id,last_message_at,created_at,updated_at) "
            "VALUES (?,?,?,'private','当前昵称','ready','当前新建议',?,999,1,1)",
            (cid, f"S:self-user_wrong-peer;S:self-user_{cid}", str(account_id), mid))

    def record(self, record_id, cid="conv-private", source="m-new", **values):
        fields = {
            "record_id": record_id, "account_id": "10", "cid": cid, "source_message_id": source,
            "row_id": 1, "created_at": SOURCE_TIME, "registered_at": SOURCE_TIME + 9999,
            "customer_id": "1688857202920777123456789", "nickname": "快照昵称", "question": "客户原问题",
            "context": "[]", "original_text": "推荐原文", "original_images": "[]", "status": "ready",
            "actual_text": "", "actual_images": "[]",
        }
        fields.update(values)
        self.db.execute(
            f"INSERT INTO ai_reply_records ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)})",
            tuple(fields.values()))

    def message(self, mid, *, direction="in", content="", image_file=None, send_time=SOURCE_TIME):
        return self.db.execute(
            "INSERT INTO messages (message_id,conversation_id,account_id,sender_id,sender_name,direction,"
            "message_type,content,image_file,send_time,received_at,raw_json,created_at) "
            "VALUES (?,'conv-private','10',?,?,?,?,?,?,?,?,'{}',1)",
            (mid, "self-user" if direction == "out" else "actual-sender-outside-S", "消息昵称", direction,
             "image" if image_file else "text", content, image_file, send_time, SOURCE_TIME + 3600))

    def download(self, account_id=10, slug="test", extra=""):
        response = self.client.get(
            f"/api/accounts/{account_id}/ai-reply-usage/export?workspaceSlug={slug}{extra}")
        self.assertEqual(response.status_code, 200, response.text if response.status_code != 200 else "")
        self.assertIn("spreadsheetml", response.headers["content-type"])
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertIn("attachment;", response.headers["content-disposition"])
        workbook = load_workbook(io.BytesIO(response.content))
        self.addCleanup(workbook.close)
        return workbook

    def row(self, record_id):
        return self.db.query_one("SELECT * FROM ai_reply_records WHERE record_id = ?", (record_id,))

    def suggestion(self):
        return self.db.query_one("SELECT * FROM conversations WHERE conversation_id = 'conv-private'")

    def test_exact_nine_columns_excel_dates_text_types_and_layout(self):
        context = [{"direction": "in", "send_time": SOURCE_TIME - 300, "content": "=上下文\n第二行"}]
        self.record("record", nickname="=昵称", question="=客户问题\n问题第二行",
                    context=json.dumps(context, ensure_ascii=False), original_text="=推荐原文\n原文第二行",
                    actual_text="=手写回复\n回复第二行", status="direct", runtime_url="http://runtime.invalid",
                    trace_id="不应额外导出", event_id="不应额外导出")
        workbook = self.download()
        self.assertEqual(len(workbook.worksheets), 1)
        sheet = workbook.active
        self.assertEqual(sheet.max_column, 9)
        self.assertEqual(sheet.max_row, 2)
        self.assertEqual([cell.value for cell in sheet[1]], HEADERS)
        self.assertEqual(sheet["A2"].value.date(), date(2026, 12, 24))
        self.assertEqual(sheet["B2"].value, time(0, 7, 33))
        self.assertEqual(sheet["A2"].data_type, "d")
        self.assertEqual(sheet["B2"].data_type, "d")
        self.assertEqual(sheet["A2"].number_format, "yyyy-mm-dd")
        self.assertEqual(sheet["B2"].number_format, "hh:mm")
        expected = {"C2": "=昵称", "D2": "1688857202920777123456789", "E2": "=客户问题\n问题第二行",
                    "F2": "客户 2026-12-24 00:02\n=上下文\n第二行", "G2": "=推荐原文\n原文第二行",
                    "H2": "=手写回复\n回复第二行", "I2": "直接采用"}
        for address, text in expected.items():
            with self.subTest(cell=address):
                self.assertEqual(sheet[address].value, text)
                self.assertEqual(sheet[address].data_type, "s")
                self.assertTrue(sheet[address].alignment.wrap_text)
                self.assertIsNone(sheet[address].hyperlink)
                self.assertIsNone(sheet[address].comment)
        self.assertEqual(sheet["D2"].number_format, "@")
        self.assertEqual(sheet.freeze_panes, "A2")
        self.assertEqual(sheet.auto_filter.ref, "A1:I2")
        self.assertGreaterEqual(sheet.column_dimensions["D"].width, 24)
        self.assertGreaterEqual(sheet.column_dimensions["F"].width, 48)
        self.assertEqual(sheet._charts, [])
        self.assertEqual(sheet._images, [])

    def test_status_mapping_and_manual_actual_reply_survive_unsettled_states(self):
        statuses = [("direct", "直接采用"), ("modified", "修改"), ("unused", "未采用"),
                    ("not_generated", "未生成"), ("generating", ""), ("ready", ""), ("", ""), ("failed", "")]
        for index, (status, _) in enumerate(statuses):
            self.record(f"status-{index}", source=f"source-{index}", row_id=index, status=status,
                        actual_text=f"手写实际回复{index}\n保留换行", error="发送失败" if not status else "")
        sheet = self.download().active
        for row, (status, label) in zip(sheet.iter_rows(min_row=2), statuses):
            with self.subTest(status=status):
                self.assertEqual(row[8].value or "", label)
                self.assertTrue(row[7].value.startswith("手写实际回复"))
                self.assertIn("\n保留换行", row[7].value)
                self.assertEqual(row[7].data_type, "s")

    def test_export_orders_all_account_records_and_enforces_workspace_scope(self):
        self.record("last", source="last", row_id=1, created_at=SOURCE_TIME + 1, nickname="第三条")
        self.record("second", source="second", row_id=30, nickname="第二条")
        self.record("first", source="first", row_id=10, nickname="第一条")
        self.record("other", cid="conv-other", account_id="20", nickname="其他账号")
        sheet = self.download(extra="&search=不存在&conversationType=group&page=99").active
        self.assertEqual([row[2] for row in sheet.iter_rows(min_row=2, values_only=True)],
                         ["第一条", "第二条", "第三条"])
        other = self.download(account_id=20, slug="other").active
        self.assertEqual(other.max_row, 2)
        self.assertEqual(other["C2"].value, "其他账号")
        for path in ("/api/accounts/20/ai-reply-usage/export?workspaceSlug=test",
                     "/api/accounts/10/ai-reply-usage/export?workspaceSlug=other",
                     "/api/accounts/999/ai-reply-usage/export?workspaceSlug=test"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_empty_export_does_not_backfill_existing_history_or_ui_suggestion(self):
        self.message("saved-history", content="已有聊天历史")
        sheet = self.download().active
        self.assertEqual(sheet.max_row, 1)
        self.assertEqual(sheet.max_column, 9)
        self.assertEqual([cell.value for cell in sheet[1]], HEADERS)
        self.assertEqual(sheet.freeze_panes, "A2")
        self.assertEqual(sheet.auto_filter.ref, "A1:I1")
        self.assertEqual(self.db.query_all("SELECT * FROM ai_reply_records"), [])

    def test_standby_without_records_table_can_export_list_and_legacy_dismiss(self):
        self.db.execute("DROP TABLE ai_reply_records")
        sheet = self.download().active
        self.assertEqual([cell.value for cell in sheet[1]], HEADERS)
        self.assertEqual(sheet.max_row, 1)
        response = self.client.get("/api/workspace/test/conversations")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["conversations"])
        self.assertTrue(all(row["suggestion"]["recordId"] == "" for row in response.json()["conversations"]))
        response = self.client.post("/api/suggestion/dismiss", json={"conversationId": "conv-private"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.suggestion()["suggestion_status"], "dismissed")
        self.assertFalse(chat_api.ai_reply_records_available(self.db))

    def test_export_uses_captured_context_and_public_image_urls(self):
        self.message("history-text", direction="out", content="生成时我方原文", send_time=SOURCE_TIME - 120)
        self.message("history-image", image_file="历史 图片.png", send_time=SOURCE_TIME - 60)
        self.message("m-new", image_file="当前图片.png")
        request_body = {
            "conversation": {"account_id": "self-user", "conversation_id": "S:real", "binding_id": "binding"},
            "current_message": {"event_id": "source-event"},
            "recent_messages": [
                {"message_id": "history-text", "direction": "out", "content": "生成时我方原文",
                 "send_time": SOURCE_TIME - 120, "message_type": "text"},
                {"message_id": "history-image", "direction": "in", "content": "[image]",
                 "send_time": SOURCE_TIME - 60, "message_type": "image",
                 "images": [{"data_url": "data:image/png;base64,SECRET"}]},
            ],
        }
        rid = ai_reply_usage.capture_request(self.db, "conv-private", "m-new", request_body, "http://runtime.invalid")
        self.db.execute("UPDATE messages SET content='现改的历史',image_file='现在的图片.png' WHERE message_id LIKE 'history-%'")
        self.db.execute("UPDATE conversations SET display_name='现在的昵称' WHERE conversation_id='conv-private'")
        self.message("future-message", content="生成后的新消息")
        self.db.execute("UPDATE ai_reply_records SET original_text='推荐文字',original_images=?,actual_text='手写实际',"
                        "actual_images=? WHERE record_id=?",
                        (json.dumps(["推荐 图片.png"]), json.dumps(["实发图片.png"]), rid))
        sheet = self.download().active
        self.assertEqual(sheet["A2"].value.date(), date(2026, 12, 24))
        self.assertEqual(sheet["B2"].value, time(0, 7, 33))
        self.assertEqual(sheet["C2"].value, "当前昵称")
        self.assertEqual(sheet["D2"].value, "actual-sender-outside-S")
        self.assertEqual(sheet["E2"].value, "[图片]\n" + PUBLIC_URL + "/media/%E5%BD%93%E5%89%8D%E5%9B%BE%E7%89%87.png")
        self.assertEqual(sheet["F2"].value,
                         "我方 2026-12-24 00:05\n生成时我方原文\n\n客户 2026-12-24 00:06\n[图片]\n"
                         + PUBLIC_URL + "/media/%E5%8E%86%E5%8F%B2%20%E5%9B%BE%E7%89%87.png")
        self.assertEqual(sheet["G2"].value, "推荐文字\n[图片]\n" + PUBLIC_URL + "/media/%E6%8E%A8%E8%8D%90%20%E5%9B%BE%E7%89%87.png")
        self.assertEqual(sheet["H2"].value, "手写实际\n[图片]\n" + PUBLIC_URL + "/media/%E5%AE%9E%E5%8F%91%E5%9B%BE%E7%89%87.png")
        self.assertNotIn("SECRET", sheet["F2"].value)
        self.assertNotIn("现改的历史", sheet["F2"].value)
        self.assertNotIn("生成后的新消息", sheet["F2"].value)

    def test_workbench_record_ids_match_current_source_and_are_loaded_in_one_batch(self):
        self.record("old", source="m-old")
        self.record("current", source="m-new", row_id=2)
        self.record("second", cid="conv-second", source="m-second")
        self.record("other", cid="conv-other", account_id="20")
        self.conversation("conv-unmatched", "missing-record")
        with patch.object(self.db, "query_all", wraps=self.db.query_all) as queries:
            response = self.client.get("/api/workspace/test/conversations")
        self.assertEqual(response.status_code, 200)
        conversations = {row["id"]: row for row in response.json()["conversations"]}
        self.assertEqual(conversations["conv-private"]["suggestion"]["recordId"], "current")
        self.assertEqual(conversations["conv-second"]["suggestion"]["recordId"], "second")
        self.assertEqual(conversations["conv-unmatched"]["suggestion"]["recordId"], "")
        self.assertNotIn("conv-other", conversations)
        record_queries = [call for call in queries.call_args_list if "FROM ai_reply_records" in call.args[0]]
        self.assertEqual(len(record_queries), 1)
        self.assertEqual(record_queries[0].args[1], ("10",))

    def test_actions_delegate_to_exact_record_without_overwriting_original(self):
        self.record("record", original_text="=不可覆盖原文\n下一行")
        for action, column in (("shown", "shown_at"), ("fill", "filled_at"), ("edit", "edited_at")):
            with self.subTest(action=action):
                body = {"conversationId": "conv-private", "recordId": "record", "action": action, "text": "编辑后的文字"}
                with patch("server.ai_reply_usage.now_ts", return_value=100):
                    self.assertEqual(self.client.post("/api/suggestion/action", json=body).status_code, 200)
                with patch("server.ai_reply_usage.now_ts", return_value=200):
                    self.assertEqual(self.client.post("/api/suggestion/action", json=body).status_code, 200)
                self.assertEqual(self.row("record")[column], 100)
        self.assertEqual(self.row("record")["original_text"], "=不可覆盖原文\n下一行")
        self.assertEqual(self.row("record")["status"], "ready")

    def test_invalid_actions_and_cross_conversation_record_ids_return_400(self):
        self.record("other", cid="conv-other", account_id="20")
        bodies = [
            {"conversationId": "conv-private", "recordId": "other", "action": "shown"},
            {"conversationId": "conv-private", "recordId": "missing", "action": "fill"},
            {"conversationId": "conv-private", "recordId": "", "action": "edit"},
            {"conversationId": "conv-private", "recordId": "other", "action": "unknown"},
        ]
        for body in bodies:
            with self.subTest(body=body):
                self.assertEqual(self.client.post("/api/suggestion/action", json=body).status_code, 400)
        for record_id in ("other", "missing"):
            response = self.client.post("/api/suggestion/dismiss",
                                        json={"conversationId": "conv-private", "recordId": record_id})
            self.assertEqual(response.status_code, 400)
        self.assertIsNone(self.row("other")["shown_at"])
        self.assertEqual(self.row("other")["status"], "ready")
        self.assertEqual(self.suggestion()["suggestion_status"], "ready")

    def test_dismissing_old_id_does_not_hide_or_settle_the_current_suggestion(self):
        self.record("old", source="m-old", original_text="旧推荐原文")
        self.record("current", source="m-new", row_id=2, original_text="新推荐原文")
        with patch("server.chat_api.ai_reply_usage.action", wraps=ai_reply_usage.action) as action:
            response = self.client.post("/api/suggestion/dismiss",
                                        json={"conversationId": "conv-private", "recordId": "old"})
        self.assertEqual(response.status_code, 200)
        action.assert_called_once_with(self.db, "conv-private", "old", "dismiss")
        self.assertEqual(self.row("old")["status"], "unused")
        self.assertEqual(self.row("current")["status"], "ready")
        self.assertEqual(self.row("old")["original_text"], "旧推荐原文")
        self.assertEqual(self.row("current")["original_text"], "新推荐原文")
        self.assertEqual(self.suggestion()["suggestion_status"], "ready")
        self.assertEqual(self.suggestion()["suggestion"], "当前新建议")
        self.assertEqual(self.suggestion()["suggestion_message_id"], "m-new")
        response = self.client.post("/api/suggestion/dismiss",
                                    json={"conversationId": "conv-private", "recordId": "current"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.row("current")["status"], "unused")
        self.assertEqual(self.suggestion()["suggestion_status"], "dismissed")

    def test_legacy_dismiss_binds_current_source_instead_of_latest_row(self):
        self.record("old", source="m-old", row_id=999)
        self.record("current", source="m-new", row_id=2)
        response = self.client.post("/api/suggestion/dismiss", json={"conversationId": "conv-private"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.row("old")["status"], "ready")
        self.assertEqual(self.row("current")["status"], "unused")
        self.assertEqual(self.suggestion()["suggestion_status"], "dismissed")

    def test_legacy_dismiss_without_current_record_does_not_settle_another_record(self):
        self.record("old", source="m-old")
        response = self.client.post("/api/suggestion/dismiss", json={"conversationId": "conv-private"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.row("old")["status"], "ready")
        self.assertEqual(self.suggestion()["suggestion_status"], "dismissed")


if __name__ == "__main__":
    unittest.main()
