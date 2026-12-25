"""AI 建议记录的状态、快照、发送关联及反馈重试；不调用真实服务。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from server import ai_reply_usage as usage, runtime_paths
from server.db import Database


class ReplyUsageTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="qimu-reply-usage-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.db = Database(root / "app.db")
        self.db.initialize(Path(__file__).resolve().parents[1] / "server" / "schema.sql")
        self.now = 10000
        for target, name, value in (
                (runtime_paths, "DATA_DIR", root / "runtime"),
                (runtime_paths, "DEPLOY_DIR", root / "deploy"),
                (runtime_paths, "_active_initializer", None)):
            item = patch.object(target, name, value)
            item.start()
            self.addCleanup(item.stop)
        self.clock = patch.object(usage, "now_ts", side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.active = patch.object(runtime_paths, "backend_is_active", return_value=True)
        self.active_mock = self.active.start()
        self.addCleanup(self.active.stop)
        self.poster_patch = patch.object(usage, "_post_feedback")
        self.poster = self.poster_patch.start()
        self.addCleanup(self.poster_patch.stop)
        network = patch("urllib.request.build_opener", side_effect=AssertionError("禁止真实网络"))
        network.start()
        self.addCleanup(network.stop)
        self.db.execute("INSERT INTO nodes VALUES ('127.0.0.2','测试',1,1)")
        self.db.execute("INSERT INTO accounts(id,node_ip,client_id,user_id,username,created_at,updated_at) "
                        "VALUES (1,'127.0.0.2',1,'self-user','客服账号',1,1)")
        self.conversation()

    def conversation(self, cid="c1", *, kind="private", real="S:unrelated_segments", account="1", name="张三"):
        self.db.execute("INSERT INTO conversations(conversation_id,wecom_conversation_id,account_id,conversation_type,"
                        "display_name,created_at,updated_at) VALUES (?,?,?,?,?,1,1)", (cid, real, account, kind, name))

    def message(self, mid, *, cid="c1", text="客户问题", direction="in", kind="text", image="", send_time=None):
        return self.db.execute(
            "INSERT INTO messages(message_id,conversation_id,account_id,sender_id,sender_name,content,message_type,"
            "direction,send_time,received_at,raw_json,image_file,created_at) VALUES (?,?, '1',?,?,?,?,?,?,?,'{}',?,?)",
            (mid, cid, "customer-outside-S" if direction == "in" else "self-user", "入站昵称", text, kind,
             direction, self.now if send_time is None else send_time, self.now, image or None, self.now))

    def register(self, mid="q1", *, cid="c1", **message):
        self.message(mid, cid=cid, **message)
        record_id = usage.register(self.db, cid, mid)
        if record_id:
            self.db.execute("UPDATE conversations SET suggestion_message_id = ?,suggestion_status = 'pending' "
                            "WHERE conversation_id = ?", (mid, cid))
        return record_id

    def capture(self, mid="q1", *, cid="c1", recent=None, binding="binding-1", url="http://runtime.invalid/v1"):
        body = {
            "conversation": {"account_id": "self-user", "binding_id": binding,
                             "conversation_id": "S:runtime-real", "conversation_type": "private"},
            "current_message": {"event_id": "event-" + mid}, "recent_messages": recent or [],
        }
        return usage.capture_request(self.db, cid, mid, body, url)

    def ready(self, mid="q1", *, cid="c1", text="建议正文", images=None, metadata=None, **message):
        record_id = self.register(mid, cid=cid, **message)
        self.capture(mid, cid=cid)
        self.generate(mid, cid=cid, text=text, images=images, metadata=metadata)
        self.db.execute("UPDATE conversations SET suggestion_status = 'ready' WHERE conversation_id = ?", (cid,))
        return record_id

    def generate(self, mid="q1", *, cid="c1", text="建议正文", images=None, metadata=None, final_action="reply"):
        images = images or []
        result = {"reply": text, "trace_id": "trace-" + mid, "final_action": final_action,
                  "reply_images": metadata if metadata is not None else [{"url": "/media/" + name} for name in images]}
        return usage.generated(self.db, cid, mid, result, images)

    def record(self, rid):
        return dict(self.db.query_one("SELECT * FROM ai_reply_records WHERE record_id = ?", (rid,)))

    def feedback(self, rid=None):
        rows = self.db.query_all("SELECT * FROM ai_reply_feedback_outbox " + ("WHERE record_id = ? " if rid else "") +
                                 "ORDER BY created_at,sequence", (rid,) if rid else ())
        return [json.loads(row["payload"]) for row in rows]

    def sent(self, op, *, text="", image="", mid=None, cid="c1"):
        mid = mid or "out-" + op + ("-image-" + str(len(usage.operation(self.db, op)["sent_files"])) if image else "-text")
        self.message(mid, cid=cid, text=text, direction="out", kind="image" if image else "text", image=image)
        usage.sent_part(self.db, op, mid, text=text, image_file=image)
        return mid

    def send(self, rid, *, text="建议正文", files=None, mentions=None, op="op1", cid="c1"):
        usage.begin_send(self.db, cid, op, rid, text, files or [], mentions or [])
        usage.start_send(self.db, op)
        if text:
            self.sent(op, text=text, cid=cid)
        for image in files or []:
            self.sent(op, image=image, cid=cid)
        usage.finish_send(self.db, op)

    def test_register_stable_snapshot_sender_not_split_from_conversation(self):
        self.message("history", text="以前", direction="out")
        self.now = 10100
        rid = self.register(send_time=9900)
        original = self.record(rid)
        self.assertEqual(original["customer_id"], "customer-outside-S")
        self.assertEqual(original["nickname"], "张三")
        self.assertEqual(original["created_at"], 9900)
        self.assertEqual([row["message_id"] for row in json.loads(original["context"])], ["history"])
        self.db.execute("UPDATE conversations SET display_name = '改名' WHERE conversation_id = 'c1'")
        self.db.execute("UPDATE messages SET sender_id = 'changed',content = 'changed' WHERE message_id = 'q1'")
        self.assertEqual(usage.register(self.db, "c1", "q1"), rid)
        self.assertEqual(self.record(rid), original)
        self.poster.assert_not_called()

    def test_private_customer_service_group_and_placeholder_nickname(self):
        self.conversation("cs", kind="customer_service", real="S:customer_service", name="未知用户")
        rid = self.register("cs-in", cid="cs", send_time=0)
        self.assertEqual(self.record(rid)["nickname"], "入站昵称")
        self.assertEqual(self.record(rid)["created_at"], self.now)
        self.conversation("group", kind="group", real="R:room")
        self.assertEqual(self.register("group-in", cid="group"), "")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM ai_reply_records")[0], 1)

    def test_capture_actual_context_scope_url_and_downloaded_images_once(self):
        self.message("image-history", kind="image", text="", image="history.png")
        rid = self.register(kind="image", text="")
        self.db.execute("UPDATE messages SET image_file = 'question.png' WHERE message_id = 'q1'")
        self.capture(recent=[{"message_id": "image-history", "content": "实际上下文",
                              "images": [{"mime_type": "image/png", "data_url": "data:image/png;base64,SECRET"}]}])
        first = self.record(rid)
        context = json.loads(first["context"])
        self.assertEqual(context[0]["content"], "实际上下文")
        self.assertEqual(context[0]["image_file"], "history.png")
        self.assertNotIn("SECRET", first["context"])
        self.assertNotIn("data_url", first["context"])
        self.assertIn("/media/question.png", first["question"])
        self.assertEqual(json.loads(first["runtime_scope"])["conversation_id"], "S:runtime-real")
        self.capture(recent=[{"content": "不替换"}], url="http://changed.invalid")
        self.assertEqual(self.record(rid), first)

    def test_superseded_pending_late_result_is_preserved_without_touching_current_ui(self):
        old = self.register()
        self.capture()
        current = self.ready("q2", text="新建议")
        self.assertEqual(self.record(old)["status"], "generating")
        ui = dict(self.db.query_one("SELECT * FROM conversations WHERE conversation_id = 'c1'"))
        self.generate(text="迟到建议")
        self.assertEqual(self.record(old)["status"], "unused")
        self.assertEqual(self.record(old)["original_text"], "迟到建议")
        self.assertEqual(self.record(current)["status"], "ready")
        self.assertEqual(dict(self.db.query_one("SELECT * FROM conversations WHERE conversation_id = 'c1'")), ui)
        self.assertEqual([row["event_type"] for row in self.feedback(old)], ["received", "decision"])
        count = len(self.feedback(old))
        self.generate(text="重复结果")
        self.assertEqual(len(self.feedback(old)), count)
        self.assertEqual(self.record(old)["original_text"], "迟到建议")

    def test_action_first_timestamps_fill_is_not_adoption_and_dismiss_idempotent(self):
        rid = self.ready()
        for event in ("shown", "fill", "edit"):
            usage.action(self.db, "c1", rid, event)
        self.now += 50
        for event in ("shown", "fill", "edit"):
            usage.action(self.db, "c1", rid, event)
        record = self.record(rid)
        self.assertEqual([record[key] for key in ("shown_at", "filled_at", "edited_at")], [10000] * 3)
        self.assertEqual(record["status"], "ready")
        with self.assertRaises(ValueError):
            usage.action(self.db, "another", rid, "fill")
        usage.action(self.db, "c1", rid, "dismiss")
        usage.action(self.db, "c1", rid, "dismiss")
        self.assertEqual(self.record(rid)["status"], "unused")
        self.assertEqual([event["adoption"] for event in self.feedback(rid)], ["pending", "rejected"])

    def test_complete_only_adopts_after_all_parts_and_normalizes_only_edges_crlf(self):
        rid = self.ready(text="第一行\r\n第二行", images=["one.png"])
        op = usage.begin_send(self.db, "c1", "op1", rid, "  第一行\n第二行  ", ["one.png"], [])
        self.assertEqual(op["state"], "new")
        self.assertEqual(usage.start_send(self.db, "op1")["state"], "sending")
        mid = self.sent("op1", text="  第一行\n第二行  ")
        usage.sent_part(self.db, "op1", mid, text="  第一行\n第二行  ")
        self.assertEqual(self.record(rid)["status"], "ready")
        self.assertEqual(self.record(rid)["actual_text"], "  第一行\n第二行  ")
        self.sent("op1", image="one.png")
        usage.finish_send(self.db, "op1")
        usage.finish_send(self.db, "op1")
        self.assertEqual(self.record(rid)["status"], "direct")
        self.assertEqual(json.loads(self.record(rid)["actual_images"]), ["one.png"])
        self.assertEqual(self.feedback(rid)[-1]["send_status"], "api_accepted")
        self.assertFalse(any(event["send_status"] == "echo_confirmed" for event in self.feedback(rid)))
        self.assertEqual(self.db.query_one("SELECT suggestion_status FROM conversations")[0], "dismissed")

    def test_modified_when_body_image_order_mentions_or_download_completeness_differ(self):
        cases = [
            ("interior", "a b", "a  b", [], [], [], None),
            ("order", "建议正文", "建议正文", ["a.png", "b.png"], ["b.png", "a.png"], [], None),
            ("mentions", "建议正文", "建议正文", [], [], ["user-at"], None),
            ("incomplete", "建议正文", "建议正文", [], [], [], [{"url": "/missing.png"}]),
        ]
        for index, (name, original, actual, images, files, mentions, metadata) in enumerate(cases):
            with self.subTest(name=name):
                cid = "case-" + str(index)
                self.conversation(cid, real="S:case-" + str(index))
                rid = self.ready(name, cid=cid, text=original, images=images, metadata=metadata)
                self.send(rid, cid=cid, text=actual, files=files, mentions=mentions, op=name)
                self.assertEqual(self.record(rid)["status"], "modified")

    def test_manual_matching_draft_never_guesses_adoption(self):
        rid = self.ready()
        self.send(None)
        self.assertEqual(self.record(rid)["status"], "unused")
        self.assertEqual(self.record(rid)["actual_text"], "建议正文")
        self.assertEqual(self.feedback(rid)[-1]["adoption"], "manual_reply")

    def test_old_draft_can_correct_unused_and_frozen_boundary_protects_new_question(self):
        old = self.ready()
        usage.action(self.db, "c1", old, "dismiss")
        usage.begin_send(self.db, "c1", "old-op", old, "建议正文", [], [])
        usage.start_send(self.db, "old-op")
        newer = self.ready("q2", text="第二个问题的建议")
        self.sent("old-op", text="建议正文")
        usage.finish_send(self.db, "old-op")
        self.assertEqual(self.record(old)["status"], "direct")
        self.assertEqual(self.record(newer)["status"], "ready")
        self.assertEqual(self.db.query_one("SELECT suggestion_status FROM conversations")[0], "ready")
        self.assertEqual(self.record(newer)["actual_text"], "")
        self.assertEqual(self.feedback(old)[-1]["adoption"], "approved_unchanged")

    def test_operation_decodes_consistently_rejects_reused_id_and_retries_only_clear_failure(self):
        rid = self.ready()
        first = usage.begin_send(self.db, "c1", "op1", rid, "建议正文", [], [])
        self.assertIs(first["sent_text"], False)
        for name in ("files", "mentions", "sent_files", "message_ids"):
            self.assertIsInstance(first[name], list)
        usage.start_send(self.db, "op1")
        usage.finish_send(self.db, "op1", error="明确拒绝")
        self.assertEqual(usage.operation(self.db, "op1")["state"], "failed")
        retry = usage.begin_send(self.db, "c1", "op1", rid, "建议正文", [], [])
        self.assertEqual(retry["state"], "new")
        usage.start_send(self.db, "op1")
        self.sent("op1", text="建议正文")
        usage.finish_send(self.db, "op1")
        self.assertEqual(usage.operation(self.db, "op1")["attempts"], 2)
        self.assertEqual(self.record(rid)["status"], "direct")
        self.assertEqual(usage.begin_send(self.db, "c1", "op1", rid, "建议正文", [], [])["state"], "sent")
        with self.assertRaises(ValueError):
            usage.begin_send(self.db, "c1", "op1", rid, "另一计划", [], [])
        with self.assertRaises(ValueError):
            usage.begin_send(self.db, "not-c1", "bad", rid, "建议正文", [], [])
        self.assertIsNone(usage.operation(self.db, "missing"))

    def test_partial_and_unknown_keep_actual_but_blank_export_status_and_do_not_retry(self):
        for index, partial in enumerate((False, True)):
            cid = "failure-" + str(index)
            self.conversation(cid, real="S:" + cid)
            rid = self.ready("q-failure-" + str(index), cid=cid, images=["image.png"])
            op = "op-failure-" + str(index)
            usage.begin_send(self.db, cid, op, rid, "建议正文", ["image.png"], [])
            usage.start_send(self.db, op)
            if partial:
                self.sent(op, cid=cid, text="建议正文")
            usage.finish_send(self.db, op, error="连接中断", uncertain=True)
            expected = "partial" if partial else "unknown"
            self.assertEqual(usage.operation(self.db, op)["state"], expected)
            self.assertEqual(self.record(rid)["status"], "")
            self.assertEqual(self.record(rid)["actual_text"], "建议正文" if partial else "")
            self.assertEqual(usage.begin_send(self.db, cid, op, rid, "建议正文", ["image.png"], [])["state"], expected)
            self.assertEqual(self.feedback(rid)[-1]["send_status"], expected)
            self.assertFalse(any(event["adoption"].startswith("approved") for event in self.feedback(rid)))

    def test_not_generated_transfer_reject_empty_and_failure_preserve_manual_actual(self):
        for index, action in enumerate(("transfer", "reject", "reply")):
            mid = "unusable-" + str(index)
            rid = self.register(mid)
            self.capture(mid)
            self.generate(mid, final_action=action, text="" if action == "reply" else "转交正文")
            self.assertEqual(self.record(rid)["status"], "not_generated")
        rid = self.register("failed")
        self.capture("failed")
        self.send(rid, op="failed-source", text="先人工回复")
        usage.failed(self.db, "c1", "failed", "生成错误")
        usage.failed(self.db, "c1", "failed", "重复错误")
        self.assertEqual(self.record(rid)["status"], "not_generated")
        self.assertEqual(self.record(rid)["original_text"], "")
        self.assertEqual(self.record(rid)["actual_text"], "先人工回复")
        self.assertEqual(self.record(rid)["error"], "生成错误")
        self.assertFalse(any(event["adoption"] == "rejected" for event in self.feedback(rid)))
        self.assertEqual(self.feedback(rid)[-1]["event_type"], "send_result")
        self.assertEqual(self.feedback(rid)[-1]["adoption"], "manual_reply")
        self.assertEqual(self.feedback(rid)[-1]["send_status"], "api_accepted")

    def test_message_cannot_belong_to_two_operations_and_record_adopted_only_once(self):
        rid = self.ready()
        self.send(rid)
        usage.begin_send(self.db, "c1", "op2", rid, "建议正文", [], [])
        usage.start_send(self.db, "op2")
        with self.assertRaises(ValueError):
            usage.sent_part(self.db, "op2", "out-op1-text", text="建议正文")
        self.sent("op2", text="建议正文")
        usage.finish_send(self.db, "op2")
        self.assertEqual(self.record(rid)["adopted_operation_id"], "op1")
        approved_operations = {event["operation_id"] for event in self.feedback(rid)
                               if event["adoption"].startswith("approved")}
        self.assertEqual(approved_operations, {"op1"})

    def test_outbound_association_uses_saved_inbound_row_boundary_even_if_observed_later(self):
        old = self.ready()
        self.now += 1
        out_row = self.message("channel-out", text="人工答复", direction="out")
        self.now += 1
        newer = self.ready("q2", text="新建议")
        message = {"message_id": "channel-out", "message_row_id": out_row, "conversation_id": "c1", "direction": "out"}
        usage.observe_outbound(self.db, message)
        usage.observe_outbound(self.db, message)
        self.assertEqual(self.record(old)["actual_text"], "人工答复")
        self.assertEqual(self.record(old)["status"], "unused")
        self.assertEqual(self.record(newer)["status"], "ready")
        self.assertEqual(self.record(newer)["actual_text"], "")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM ai_reply_outbound")[0], 1)

    def test_unregistered_new_question_does_not_attach_manual_reply_to_already_answered_record(self):
        old = self.ready()
        self.send(old)
        self.now += 1
        self.message("not-ai-question", text="未登记的新问题")
        self.now += 1
        row = self.message("manual-for-new-question", text="新问题答复", direction="out")
        usage.observe_outbound(self.db, {"conversation_id": "c1", "direction": "out", "message_row_id": row,
                                        "message_id": "manual-for-new-question"})
        self.assertEqual(self.record(old)["actual_text"], "建议正文")
        op = usage.begin_send(self.db, "c1", "new-manual", None, "另一个答复", [], [])
        self.assertEqual(op["target_record_id"], "")

    def test_ui_echo_replacement_and_early_dedup_update_ids_without_repeating_actual(self):
        rid = self.ready()
        self.send(rid)
        local = self.db.query_one("SELECT * FROM messages WHERE message_id = 'out-op1-text'")
        usage.observe_outbound(self.db, {"conversation_id": "c1", "message_id": "channel-real",
                                        "message_row_id": local["id"], "direction": "out", "outbound_echo": True})
        usage.observe_outbound(self.db, {"conversation_id": "c1", "message_id": "channel-real",
                                        "message_row_id": local["id"], "direction": "out", "outbound_echo": True})
        self.assertEqual(self.db.query_one("SELECT message_id FROM messages WHERE id = ?", (local["id"],))[0], "out-op1-text")
        self.assertEqual(usage.operation(self.db, "op1")["message_ids"], ["channel-real"])
        self.assertEqual(self.record(rid)["actual_text"], "建议正文")
        echoes = [event for event in self.feedback(rid) if event["event_type"] == "channel_echo"]
        self.assertEqual(len(echoes), 1)
        self.assertEqual(echoes[0]["send_status"], "echo_confirmed")
        self.assertEqual(echoes[0]["outbound_message_ids"], ["channel-real"])
        self.db.execute("UPDATE messages SET message_id = 'channel-real' WHERE id = ?", (local["id"],))
        usage.observe_outbound(self.db, {"conversation_id": "c1", "message_id": "channel-real", "direction": "out"})
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM ai_reply_outbound")[0], 1)
        self.assertEqual(self.record(rid)["status"], "direct")

    def test_recent_identical_ui_send_echo_is_deduplicated_after_new_question(self):
        rid = self.ready()
        self.send(rid)
        new = self.ready("q2", text="新建议")
        row = self.message("separately-stored-echo", text="建议正文", direction="out")
        usage.observe_outbound(self.db, {"conversation_id": "c1", "message_id": "separately-stored-echo",
                                        "row_id": row, "direction": "out"})
        self.assertEqual(self.record(rid)["actual_text"], "建议正文")
        self.assertEqual(self.record(new)["actual_text"], "")
        self.assertEqual(self.record(new)["status"], "ready")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM ai_reply_outbound")[0], 1)

    def test_generation_after_manual_reply_is_unused_in_entire_frozen_question_range(self):
        old = self.register()
        self.capture()
        newer = self.register("q2")
        self.capture("q2")
        self.send(None, text="已手写回复")
        self.generate()
        self.generate("q2")
        self.assertEqual(self.record(old)["status"], "unused")
        self.assertEqual(self.record(newer)["status"], "unused")
        self.assertEqual(self.record(newer)["actual_text"], "已手写回复")
        self.assertEqual(self.feedback(newer)[-1]["adoption"], "manual_reply")

    def test_recover_stale_sending_unknown_never_resends_chat_and_current_owner_untouched(self):
        rid = self.ready()
        usage.begin_send(self.db, "c1", "op1", rid, "建议正文", [], [])
        usage.start_send(self.db, "op1")
        usage.recover(self.db)
        self.assertEqual(usage.operation(self.db, "op1")["state"], "sending")
        self.db.execute("UPDATE ai_reply_operations SET owner = 'old-process' WHERE operation_id = 'op1'")
        usage.recover(self.db)
        self.assertEqual(usage.operation(self.db, "op1")["state"], "unknown")
        self.assertEqual(self.record(rid)["status"], "")
        self.assertTrue(all(json.loads(call.args[1])["send_status"] != "api_accepted" for call in self.poster.call_args_list))

    def test_feedback_retry_id_payload_sequence_scope_url_identity_stay_frozen(self):
        rid = self.ready()
        usage.action(self.db, "c1", rid, "dismiss")
        original = self.feedback(rid)
        self.assertEqual([event["sequence"] for event in original], [1, 2])
        self.assertEqual(original[0]["binding_id"], "binding-1")
        self.assertEqual(original[0]["conversation_type"], "real")
        self.poster.assert_not_called()
        self.poster.side_effect = OSError("测试断网")
        usage.recover(self.db)
        self.assertEqual(self.poster.call_count, 1)
        row = self.db.query_one("SELECT * FROM ai_reply_feedback_outbox WHERE record_id = ? AND sequence = 1", (rid,))
        self.assertEqual(row["attempts"], 1)
        self.assertGreater(row["next_attempt_at"], self.now)
        self.assertIn("测试断网", row["error"])
        self.db.execute("INSERT INTO general_settings VALUES ('runtimeUrl','http://new.invalid',1)")
        usage.recover(self.db)
        self.assertEqual(self.poster.call_count, 1)
        self.now = row["next_attempt_at"]
        self.poster.side_effect = None
        usage.recover(Database(self.db.path))
        payloads = [json.loads(call.args[1]) for call in self.poster.call_args_list]
        self.assertEqual(payloads, [original[0], original[0], original[1]])
        self.assertTrue(all(call.args[0] == "http://runtime.invalid/v1/api/reply-feedback" for call in self.poster.call_args_list))
        self.assertEqual(self.feedback(rid), original)
        usage.recover(self.db)
        self.assertEqual(self.poster.call_count, 3)
        identity = original[0]["source_instance_id"]
        other = self.ready("q2")
        self.assertEqual(self.feedback(other)[0]["source_instance_id"], identity)

    def test_conflict_long_backoff_blocks_same_record_but_other_records_progress(self):
        rid = self.ready()
        usage.action(self.db, "c1", rid, "dismiss")
        other = self.ready("q2")
        self.poster.side_effect = [HTTPError("http://runtime.invalid", 409, "scope conflict", None, None), None]
        usage.recover(self.db)
        pending = self.db.query_one("SELECT * FROM ai_reply_feedback_outbox WHERE record_id = ? AND sequence = 1", (rid,))
        self.assertEqual(pending["next_attempt_at"], self.now + 3600)
        self.assertEqual(self.poster.call_count, 2)
        self.assertEqual(json.loads(self.poster.call_args_list[1].args[1])["reply_record_id"], other)

    def test_standby_neither_posts_feedback_nor_mutates_stale_operation(self):
        rid = self.ready()
        usage.begin_send(self.db, "c1", "op1", rid, "建议正文", [], [])
        usage.start_send(self.db, "op1")
        self.db.execute("UPDATE ai_reply_operations SET owner = 'old' WHERE operation_id = 'op1'")
        self.active_mock.return_value = False
        usage.recover(self.db)
        self.poster.assert_not_called()
        self.assertEqual(usage.operation(self.db, "op1")["state"], "sending")

    def test_no_trace_cannot_reject_empty_binding_uses_verified_runtime_default(self):
        rid = self.register()
        self.capture(binding="")
        usage.failed(self.db, "c1", "q1", "没有生成结果")
        usage.action(self.db, "c1", rid, "dismiss")
        self.assertEqual(self.feedback(rid), [])
        self.send(rid, text="纯人工答复", files=["actual.png"])
        event = self.feedback(rid)[-1]
        self.assertEqual(event["binding_id"], "public")
        self.assertEqual(event["adoption"], "manual_reply")
        self.assertEqual(event["attachments"], [{"name": "actual.png", "content_type": "image/png"}])
        self.assertEqual(self.record(rid)["status"], "not_generated")

    def test_unrequested_superseded_record_finishes_but_inflight_record_keeps_waiting(self):
        unrequested = self.register()
        inflight = self.register("q2")
        self.capture("q2")
        self.register("q3")
        self.assertEqual(self.record(unrequested)["status"], "not_generated")
        self.assertEqual(self.record(unrequested)["error"], "被后续消息替代，尚未请求AI")
        self.assertEqual(self.record(inflight)["status"], "generating")
        self.assertIsNone(self.record(inflight)["generated_at"])
        self.generate("q2", text="在途迟到正文")
        self.assertEqual(self.record(inflight)["status"], "unused")

    def test_multi_part_real_echo_has_full_content_and_no_local_ids_in_feedback(self):
        rid = self.ready(images=["a.png", "b.png"])
        self.send(rid, files=["a.png", "b.png"])
        result = self.feedback(rid)[-1]
        self.assertEqual(result["outbound_message_ids"], [])
        for index, row in enumerate(self.db.query_all("SELECT * FROM messages WHERE direction = 'out' ORDER BY id")):
            usage.observe_outbound(self.db, {"conversation_id": "c1", "direction": "out", "message_row_id": row["id"],
                                            "message_id": "real-" + str(index), "outbound_echo": True})
        echoes = [event for event in self.feedback(rid) if event["event_type"] == "channel_echo"]
        self.assertEqual(len(echoes), 3)
        for echo in echoes:
            self.assertEqual(echo["final_content"], "建议正文")
            self.assertEqual([file["name"] for file in echo["attachments"]], ["a.png", "b.png"])
            self.assertTrue(all(not mid.startswith("out-") for mid in echo["outbound_message_ids"]))
        usage.recover(self.db)
        posted = [json.loads(call.args[1]) for call in self.poster.call_args_list]
        self.assertEqual([event["sequence"] for event in posted], list(range(1, len(posted) + 1)))
        self.assertTrue(any(event["event_type"] == "channel_echo" for event in posted))

    def test_all_registration_and_feedback_changes_roll_back_with_caller_transaction(self):
        self.message("q1")
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.db.transaction():
                usage.register(self.db, "c1", "q1")
                self.capture()
                self.generate()
                raise RuntimeError("rollback")
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM ai_reply_records")[0], 0)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM ai_reply_feedback_outbox")[0], 0)
        self.assertEqual(self.db.query_one("SELECT COUNT(*) FROM general_settings")[0], 0)

    def test_at_only_operation_and_feedback_transport_have_no_proxy_and_short_timeout(self):
        rid = self.ready()
        op = usage.begin_send(self.db, "c1", "at-only", rid, "", [], ["person"])
        self.assertEqual(op["state"], "new")
        self.poster_patch.stop()
        response = Mock()
        response.read.return_value = b'{"ok":true,"duplicate":true}'
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        opener = Mock()
        opener.open.return_value = response
        with patch("urllib.request.build_opener", return_value=opener) as build:
            usage._post_feedback("http://runtime.invalid/api/reply-feedback", '{"fixed":true}')
        self.assertEqual(build.call_args.args[0].proxies, {})
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 8)
        self.assertEqual(opener.open.call_args.args[0].data, b'{"fixed":true}')


if __name__ == "__main__":
    unittest.main()
