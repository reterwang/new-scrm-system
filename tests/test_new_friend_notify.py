"""结果提醒的离线测试：仅临时数据库、假密钥、假飞书接口，不启动后台。"""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from server import new_friend_notify as notify
from server.db import Database
from server.feishu import FeishuBot, FeishuError


class ActiveGate:
    def __init__(self):
        self.active = True
        self.depth = 0
        self.switch_requested = False

    @contextmanager
    def work(self):
        admitted = self.active or self.depth > 0
        if admitted:
            self.depth += 1
        try:
            yield admitted
        finally:
            if admitted:
                self.depth -= 1
                if not self.depth and self.switch_requested:
                    self.active = False


class FakeSecrets:
    def get(self, key):
        if key not in {"asset:1", "asset:2"}:
            raise AssertionError("unexpected offline secret")
        return "offline-secret"


class NewFriendNotifyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Database(Path(temp.name) / "offline.sqlite3")
        self.now = 1798070400.0
        self.counter = 0
        self.gate = ActiveGate()
        self.calls = []
        self.delivered = {}
        self.failures = 0
        self.interrupt = False
        self.during_request = None
        self.settings = {"settingNewFriend": True, "newFriendResultBot": 1, "newFriendResultChat": "oc_results"}
        with self.db.connection() as connection:
            connection.executescript("""
                CREATE TABLE assets(id INTEGER PRIMARY KEY,kind TEXT,config TEXT);
                CREATE TABLE accounts(id INTEGER PRIMARY KEY,user_id TEXT,username TEXT);
                CREATE TABLE workspaces(id INTEGER PRIMARY KEY,name TEXT,slug TEXT,settings TEXT);
                CREATE TABLE workspace_accounts(account_id INTEGER PRIMARY KEY,workspace_id INTEGER);
                CREATE TABLE conversations(conversation_id TEXT PRIMARY KEY,account_id TEXT,
                    wecom_conversation_id TEXT,display_name TEXT);
                CREATE TABLE new_friend_sessions(session_key TEXT PRIMARY KEY,created_at REAL,workspace_id INTEGER,
                    account_id INTEGER,conversation_id TEXT,wecom_conversation_id TEXT,peer_id TEXT,self_user_id TEXT,
                    config_json TEXT,status TEXT,phase TEXT,state_json TEXT);
                CREATE TABLE new_friend_sends(id INTEGER PRIMARY KEY AUTOINCREMENT,session_key TEXT,kind TEXT,
                    content TEXT,status TEXT,request_json TEXT,result_json TEXT,created_at REAL);
            """ + notify.SCHEMA)
            connection.execute("INSERT INTO assets VALUES(1,'feishu',?)", (json.dumps({"appId": "offline-app"}),))
            connection.execute("INSERT INTO assets VALUES(2,'feishu',?)", (json.dumps({"appId": "other-app"}),))
            connection.execute("INSERT INTO accounts VALUES(1,'self-user','测试账号')")
            connection.execute("INSERT INTO workspaces VALUES(1,'测试分组','offline-team',?)", (json.dumps(self.settings),))
            connection.execute("INSERT INTO workspace_accounts VALUES(1,1)")
        for mock in (
            patch.object(notify, "active_work", self.gate.work),
            patch.object(notify, "public_base_url", return_value="http://offline.invalid:18300"),
            patch.object(FeishuBot, "request", side_effect=self.request),
            patch.object(FeishuBot, "_raw", side_effect=AssertionError("network is forbidden")),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.session = self.make_session()

    def request(self, method, path, payload=None):
        self.assertGreater(self.gate.depth, 0)
        self.assertIsNone(getattr(self.db._local, "connection", None), "HTTP must not hold a database transaction")
        self.assertEqual((method, path), ("POST", "/im/v1/messages?receive_id_type=chat_id"))
        row = self.db.query_one("SELECT * FROM new_friend_result_notifications WHERE request_id=?", (payload["uuid"],))
        self.assertEqual(row["status"], "sending", "checkpoint must be committed before HTTP")
        self.calls.append(copy.deepcopy(payload))
        message_id = self.delivered.setdefault(payload["uuid"], f"om_offline_{len(self.delivered) + 1}")
        if self.during_request:
            self.during_request()
        if self.interrupt:
            self.interrupt = False
            raise KeyboardInterrupt("offline process stopped after remote acceptance")
        if self.failures:
            self.failures -= 1
            raise FeishuError("离线响应丢失")
        return {"message_id": message_id}

    def make_session(self, **changes):
        self.counter += 1
        session = {"session_key": f"session-{self.counter}", "created_at": self.now - 120,
                   "workspace_id": 1, "account_id": 1, "conversation_id": f"conv_private_{self.counter}",
                   "wecom_conversation_id": f"S:real-{self.counter}", "peer_id": f"customer-{self.counter}",
                   "self_user_id": "self-user", "config_json": json.dumps({"newFriendResultBot": 2,
                   "newFriendResultChat": "oc_trigger_snapshot"}), "status": "completed", "phase": "finished",
                   "state_json": "{}"}
        session.update(changes)
        with self.db.transaction() as connection:
            connection.execute("INSERT OR REPLACE INTO new_friend_sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", tuple(session.values()))
            connection.execute("INSERT OR REPLACE INTO conversations VALUES(?,?,?,?)", (
                session["conversation_id"], str(session["account_id"]), session["wecom_conversation_id"], "测试客户"))
        return session

    def state(self, intent="A", attitude="unknown", latest="想买 iPhone 15 256G"):
        classification = {"intent": intent, "group_attitude": attitude, "is_refusal": attitude == "refuse",
                          "reason": "客户表达了当前诉求", "concern": "想先了解成色", "demand": {
                              "model": "iPhone 15", "memory": "256G", "condition": "九成新", "budget": "4000",
                              "purchase_time": "本周"}}
        history = [{"role": "customer", "content": "更早的客户回复"}, {"role": "assistant", "content": "已加强邀群"}]
        if latest is not None:
            history += [{"role": "customer", "content": latest}, {"role": "assistant", "content": "助手的收尾回复"}]
        return {"last_intent": intent, "last_classification": classification, "history": history}

    def add_group(self, session=None, state=None, *, group_id=None, status="sent", greeting_status="sent",
                  confirmed=True, simulated=False, old=False, request_changes=None):
        session = session or self.session
        group_id = group_id if group_id is not None else f"R:group-{self.counter}"
        result = {"group_id": group_id, "confirmed": confirmed, "simulated": simulated}
        created = session["created_at"] + (-1 if old else 1)
        with self.db.transaction() as connection:
            group_send_id = connection.execute(
                "INSERT INTO new_friend_sends(session_key,kind,status,result_json,created_at) VALUES (?,'create_group',?,?,?)",
                (session["session_key"], status, json.dumps(result), created)).lastrowid
            request = {"group_send_id": group_send_id, "wecom_conversation_id": group_id, **(request_changes or {})}
            connection.execute(
                "INSERT INTO new_friend_sends(session_key,kind,status,request_json,created_at) VALUES (?,'group_greeting',?,?,?)",
                (session["session_key"], greeting_status, json.dumps(request), created))
        if state is not None:
            state["group"] = result
        return group_send_id

    def enqueue(self, state=None, action="handoff", session=None):
        session = session or self.session
        state = state if state is not None else self.state("E")
        with self.db.transaction() as connection:
            return notify.enqueue(connection, session, state, action, self.now)

    def process(self):
        return notify.process_once(self.db, FakeSecrets(), clock=lambda: self.now)

    def rows(self):
        return [dict(row) for row in self.db.query_all("SELECT * FROM new_friend_result_notifications ORDER BY id")]

    def save_settings(self, value=None):
        self.db.execute("UPDATE workspaces SET settings=? WHERE id=1", (json.dumps(self.settings if value is None else value),))

    def card_text(self, row):
        return "\n".join(element.get("content", "") for element in json.loads(row["card_json"])["body"]["elements"])

    def test_actual_group_results_include_all_branches_and_timeouts(self):
        cases = [("A", "unknown", "business_branch", "当下明确需求"), ("B", "unknown", "business_branch", "近期观望"),
                 ("C", "unknown", "business_branch", "未来需求"), ("D1", "unknown", "business_branch", "同行采购"),
                 ("D2", "agree", "customer_agreed", "客户明确同意"), ("F", "unknown", None, "F 沉默分支"),
                 ("D2", "unknown", "d2_timeout", "D2 加强邀群后等待超时")]
        for intent, attitude, completion_reason, expected in cases:
            with self.subTest(intent=intent, attitude=attitude):
                session = self.make_session()
                state = self.state(intent, attitude)
                if completion_reason:
                    state["completion_reason"] = completion_reason
                if intent == "D2" and attitude == "agree":
                    state["classification"] = {"reason": "客户明确同意", "concern": "", "demand": {}}
                if intent == "F":
                    state["history"] = [{"role": "assistant", "content": "首条话术"}]
                self.add_group(session, state)
                self.assertEqual(self.enqueue(state, "complete_group", session), 1)
                row = self.rows()[-1]
                self.assertEqual(row["outcome"], "group_created")
                self.assertIn(expected, self.card_text(row))
                self.assertIn("入群招呼语已发送", self.card_text(row))
        self.assertEqual(self.calls, [])

    def test_d2_group_explanation_uses_completion_reason_instead_of_initial_attitude(self):
        cases = [("d2_timeout", "agree", "D2 加强邀群后等待超时", "客户明确同意入群"),
                 ("customer_agreed", "unknown", "客户明确同意入群", "等待超时"),
                 (None, "agree", "按既定流程完成建群", "客户明确同意入群"),
                 (None, "unknown", "按既定流程完成建群", "等待超时")]
        for completion_reason, initial_attitude, expected, excluded in cases:
            with self.subTest(completion_reason=completion_reason, initial_attitude=initial_attitude):
                session, state = self.make_session(), self.state("D2", initial_attitude)
                if completion_reason:
                    state["completion_reason"] = completion_reason
                self.add_group(session, state)
                self.assertEqual(self.enqueue(state, "complete_group", session), 1)
                row = self.rows()[-1]
                self.assertEqual(row["outcome"], "group_created")
                text = self.card_text(row)
                self.assertIn(expected, text)
                self.assertNotIn(excluded, text)
                if completion_reason is None:
                    self.assertNotIn("等待超时", text)
                    self.assertNotIn("客户明确同意入群", text)
        self.assertEqual(self.calls, [])

    def test_incomplete_and_mismatched_group_results_never_notify_success(self):
        cases = [dict(status="sending"), dict(status="unknown"), dict(confirmed=False), dict(simulated=True),
                 dict(group_id="R:"), dict(group_id="conv_internal"), dict(group_id="R:bad space"),
                 dict(group_id="R:bad\u200b"), dict(greeting_status="pending"), dict(greeting_status="unknown"),
                 dict(request_changes={"group_send_id": -1}), dict(request_changes={"wecom_conversation_id": "R:other"}),
                 dict(old=True)]
        self.assertEqual(self.enqueue(self.state(), "complete_group"), 0)
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                session, state = self.make_session(), self.state()
                self.add_group(session, state, **kwargs)
                self.assertEqual(self.enqueue(state, "complete_group", session), 0)
        session, state = self.make_session(), self.state()
        self.add_group(session, state)
        state["group"]["group_id"] = "R:different-final-group"
        self.assertEqual(self.enqueue(state, "complete_group", session), 0)
        self.assertEqual(self.rows(), [])

    def test_only_completed_terminal_actions_notify(self):
        for status, action in (("awaiting_reply", "complete_group"), ("delivering", "handoff"),
                               ("awaiting_d2", "finish"), ("completed", "opening"), ("completed", "await_d2")):
            with self.subTest(status=status, action=action):
                session = self.make_session(status=status)
                self.assertEqual(self.enqueue(self.state("D2"), action, session), 0)
        state = self.state("D2")
        self.add_group(self.session, state)
        for action in ("handoff", "stop_contact", "finish"):
            self.assertEqual(self.enqueue(state, action), 0)
        self.assertEqual(self.rows(), [])

    def test_three_cards_differ_and_preserve_exact_links_and_safe_customer_text(self):
        group_state = self.state()
        self.add_group(self.session, group_state, group_id="R:actual-group")
        self.db.execute("INSERT INTO conversations VALUES('conv_group_found','1','R:actual-group','客户群')")
        self.enqueue(group_state, "complete_group")
        handoff_session = self.make_session()
        latest = '最后客户的退货诉求 <at id="all">hi</at> **客户** [链接](http://bad)\n' + "长" * 1000
        handoff = self.state("E", latest=latest)
        handoff["classification"] = {"reason": "售后退货诉求", "concern": "退款进度", "demand": {"budget": "客户原预算"}}
        self.enqueue(handoff, "handoff", handoff_session)
        no_action_session = self.make_session()
        self.enqueue(self.state("D2", "refuse", "还是不想加群"), "stop_contact", no_action_session)
        finish_session = self.make_session()
        self.enqueue(self.state("D2", "unknown", "以后看看"), "finish", finish_session)
        rows = self.rows()
        cards = [json.loads(row["card_json"]) for row in rows]
        self.assertEqual([card["header"]["template"] for card in cards[:3]], ["green", "orange", "grey"])
        self.assertEqual([card["header"]["title"]["content"] for card in cards[:3]], ["拉群成功", "需要客服处理", "无需继续处理"])
        self.assertEqual([row["outcome"] for row in rows], ["group_created", "handoff", "no_action", "no_action"])
        self.assertIn("待客服人工接手", self.card_text(rows[1]))
        self.assertIn("不代表已派单", self.card_text(rows[1]))
        self.assertIn("售后退货诉求", self.card_text(rows[1]))
        self.assertIn("退款进度", self.card_text(rows[1]))
        self.assertIn("客户原预算", self.card_text(rows[1]))
        self.assertIn("再次明确拒绝", self.card_text(rows[2]))
        self.assertIn("再次回复，但未明确同意", self.card_text(rows[3]))
        for row in rows[2:]:
            self.assertIn("本次无需继续处理", self.card_text(row))
        text = self.card_text(rows[1])
        self.assertIn("最后客户的退货诉求", text)
        self.assertNotIn("更早的客户回复", text)
        self.assertNotIn("本轮未记录客户文字回复", text)
        self.assertNotIn("<at", text)
        self.assertNotIn("**客户**", text)
        self.assertNotIn("[链接]", text)
        self.assertIn("&lt;at", text)
        self.assertIn("…", text)
        self.assertNotIn("长" * 801, text)
        self.assertNotIn("助手的收尾回复", text)
        for index, session in enumerate((self.session, handoff_session, no_action_session, finish_session)):
            self.assertIn("测试客户", self.card_text(rows[index]))
            self.assertIn("测试账号", self.card_text(rows[index]))
            self.assertIn("测试分组", self.card_text(rows[index]))
            self.assertIn("北京时间", self.card_text(rows[index]))
            buttons = [item for item in cards[index]["body"]["elements"] if item["tag"] == "button"]
            target = parse_qs(urlsplit(buttons[0]["behaviors"][0]["default_url"]).query)
            self.assertEqual(target, {"workspace": ["offline-team"], "account": ["1"], "conversation": [session["conversation_id"]]})
        self.assertEqual(len([item for item in cards[0]["body"]["elements"] if item["tag"] == "button"]), 2)
        self.assertIn("conv_group_found", json.dumps(cards[0]))
        session, state = self.make_session(), self.state("F")
        self.add_group(session, state)
        self.enqueue(state, "complete_group", session)
        buttons = [item for item in json.loads(self.rows()[-1]["card_json"])["body"]["elements"] if item["tag"] == "button"]
        self.assertEqual(len(buttons), 1, "missing group conversation must not invent an internal ID")

    def test_registration_rolls_back_and_deduplicates_each_source_incarnation(self):
        self.db.execute("UPDATE new_friend_sessions SET status='delivering' WHERE session_key=?", (self.session["session_key"],))
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.db.transaction() as connection:
                connection.execute("UPDATE new_friend_sessions SET status='completed' WHERE session_key=?", (self.session["session_key"],))
                notify.enqueue(connection, self.session, self.state("E"), "handoff", self.now)
                raise RuntimeError("rollback")
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.db.query_one("SELECT status FROM new_friend_sessions")["status"], "delivering")
        self.db.execute("UPDATE new_friend_sessions SET status='completed'")
        self.assertEqual(self.enqueue(), 1)
        first = self.rows()[0]
        self.assertEqual((first["bot_asset_id"], first["chat_id"], first["bot_app_id"]), (1, "oc_results", "offline-app"))
        self.assertEqual(self.enqueue(self.state("D2"), "finish"), 0)
        self.assertEqual(self.rows()[0], first)
        renewed = self.make_session(session_key=self.session["session_key"], created_at=self.now)
        self.assertEqual(self.enqueue(session=renewed), 1)
        self.assertEqual(len(self.rows()), 2)
        self.assertNotEqual(self.rows()[0]["request_id"], self.rows()[1]["request_id"])
        self.assertEqual(self.calls, [])

    def test_unconfigured_targets_skip_without_fallback_or_historical_backfill(self):
        settings = {"settingNewFriend": True, "notifyAsset": 1, "notifyChat": "oc_other_feature", "newFriendTableBot": 1}
        self.save_settings(settings)
        self.enqueue()
        row = self.rows()[0]
        self.assertEqual(row["status"], "skipped")
        self.assertIn("未配置", row["error"])
        self.save_settings()
        self.make_session()  # 完成历史没有 outbox，recover 不遍历补登记。
        with patch.object(notify.time, "time", return_value=self.now):
            notify.recover(self.db)
        self.assertEqual(self.process(), 0)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["status"], "skipped")
        self.assertEqual(self.calls, [])

    def test_retry_uses_fixed_uuid_and_stops_after_three_attempts(self):
        self.enqueue()
        self.failures = 3
        request_id = self.rows()[0]["request_id"]
        for attempts, delay in ((1, 30), (2, 60), (3, 60)):
            self.assertEqual(self.process(), 0)
            row = self.rows()[0]
            self.assertEqual(row["attempts"], attempts)
            self.assertEqual(row["next_attempt_at"], self.now + delay)
            self.assertIn("离线响应丢失", row["error"])
            if attempts < 3:
                self.assertEqual(row["status"], "pending")
                self.assertEqual(self.process(), 0)
            self.now += delay
        self.assertEqual(self.rows()[0]["status"], "failed")
        self.assertEqual(self.process(), 0)
        self.assertEqual([call["uuid"] for call in self.calls], [request_id] * 3)
        self.assertEqual(len(self.delivered), 1)
        self.assertTrue(all(call["msg_type"] == "interactive" for call in self.calls))

    def test_restart_recovers_only_existing_queue_with_same_uuid(self):
        self.enqueue()
        self.interrupt = True
        with self.assertRaises(KeyboardInterrupt):
            self.process()
        before = self.rows()[0]
        self.assertEqual((before["status"], before["attempts"]), ("sending", 1))
        self.make_session()
        self.now += 30
        with patch.object(notify.time, "time", return_value=self.now):
            notify.recover(self.db)
        self.assertEqual(self.rows()[0]["status"], "pending")
        self.assertEqual(self.process(), 1)
        after = self.rows()[0]
        self.assertEqual((after["status"], after["attempts"], after["error"]), ("sent", 2, ""))
        self.assertEqual(after["message_id"], "om_offline_1")
        self.assertEqual([call["uuid"] for call in self.calls], [before["request_id"]] * 2)
        self.assertEqual(len(self.delivered), 1)
        self.assertEqual(len(self.rows()), 1)

    def test_long_interruption_requires_review_instead_of_resending(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.enqueue(session=self.make_session())
                self.interrupt, self.failures = interrupted, 0 if interrupted else 1
                if interrupted:
                    with self.assertRaises(KeyboardInterrupt):
                        self.process()
                else:
                    self.process()
                calls = len(self.calls)
                self.now += 3601
                if interrupted:
                    with patch.object(notify.time, "time", return_value=self.now):
                        notify.recover(self.db)
                self.process()
                row = self.rows()[-1]
                self.assertEqual(row["status"], "needs_review")
                self.assertIn("人工核对", row["error"])
                self.assertEqual(row["attempts"], 1)
                self.assertEqual(len(self.calls), calls)

    def test_unattempted_old_queue_starts_its_uuid_window_at_first_attempt(self):
        self.enqueue()
        self.now += 2 * 86400
        self.failures = 1
        self.process()
        row = self.rows()[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["first_attempt_at"], self.now)
        self.now += 30
        self.assertEqual(self.process(), 1)
        self.assertEqual(self.rows()[0]["status"], "sent")

    def test_changed_targets_scope_identity_and_cleared_sources_cancel(self):
        for change in ("bot", "chat", "app_id", "disabled", "workspace", "account_identity", "cleared", "replaced", "status"):
            with self.subTest(change=change):
                self.save_settings()
                self.db.execute("UPDATE assets SET config=? WHERE id=1", (json.dumps({"appId": "offline-app"}),))
                self.db.execute("UPDATE workspace_accounts SET workspace_id=1")
                self.db.execute("UPDATE accounts SET user_id='self-user'")
                session = self.make_session()
                self.enqueue(session=session)
                if change in {"bot", "chat", "disabled"}:
                    key, value = {"bot": ("newFriendResultBot", 2), "chat": ("newFriendResultChat", "oc_changed"),
                                  "disabled": ("settingNewFriend", False)}[change]
                    self.save_settings({**self.settings, key: value})
                elif change == "app_id":
                    self.db.execute("UPDATE assets SET config=? WHERE id=1", (json.dumps({"appId": "changed-app"}),))
                elif change == "workspace":
                    self.db.execute("UPDATE workspace_accounts SET workspace_id=2")
                elif change == "account_identity":
                    self.db.execute("UPDATE accounts SET user_id='changed-user'")
                elif change == "cleared":
                    self.db.execute("DELETE FROM new_friend_sessions WHERE session_key=?", (session["session_key"],))
                elif change == "replaced":
                    self.db.execute("UPDATE new_friend_sessions SET created_at=created_at+1 WHERE session_key=?", (session["session_key"],))
                else:
                    self.db.execute("UPDATE new_friend_sessions SET status='cancelled' WHERE session_key=?", (session["session_key"],))
                self.assertEqual(self.process(), 0)
                self.assertEqual(self.rows()[-1]["status"], "cancelled")
                self.assertTrue(self.rows()[-1]["error"])
        self.assertEqual(self.calls, [])

    def test_final_preflight_rechecks_target_and_loaded_bot_identity(self):
        original_loader = notify.load_feishu_bot
        self.enqueue()

        def change_after_load(*args):
            bot = original_loader(*args)
            self.save_settings({**self.settings, "newFriendResultChat": "oc_changed"})
            return bot

        with patch.object(notify, "load_feishu_bot", side_effect=change_after_load):
            self.assertEqual(self.process(), 0)
        self.assertEqual(self.rows()[-1]["status"], "cancelled")
        self.save_settings()
        self.enqueue(session=self.make_session())
        with patch.object(notify, "load_feishu_bot", return_value=FeishuBot("wrong-app", "offline-secret")):
            self.assertEqual(self.process(), 0)
        self.assertEqual(self.rows()[-1]["status"], "cancelled")
        self.assertEqual(self.calls, [])

    def test_active_lock_covers_send_and_sent_checkpoint(self):
        self.enqueue()
        self.gate.active = False
        self.assertEqual(self.process(), 0)
        self.assertEqual(self.rows()[0]["attempts"], 0)
        self.gate.active = True
        self.during_request = lambda: setattr(self.gate, "switch_requested", True)
        self.assertEqual(self.process(), 1)
        self.assertFalse(self.gate.active)
        self.assertEqual(self.rows()[0]["status"], "sent")
        self.assertEqual(self.gate.depth, 0)
        self.assertEqual(len(self.calls), 1)

    def test_send_card_uuid_is_optional_for_existing_callers(self):
        bot = FeishuBot("offline-app", "offline-secret")
        with patch.object(bot, "request", return_value={"message_id": "om_existing"}) as request:
            self.assertEqual(bot.send_card("oc_existing", {"body": "卡片"}), "om_existing")
            self.assertNotIn("uuid", request.call_args.args[2])
            bot.send_card("oc_existing", {"body": "卡片"}, uuid="fixed-uuid")
            self.assertEqual(request.call_args.args[2]["uuid"], "fixed-uuid")


if __name__ == "__main__":
    unittest.main()
