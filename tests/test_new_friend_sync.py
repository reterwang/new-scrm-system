"""离线验证新好友客户表同步；不读取密钥或正式数据库，不调用外部服务。"""
from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from server import new_friend_sync as sync
from server.db import Database
from server.feishu import FeishuBot, FeishuError


class ActiveGate:
    def __init__(self):
        self.active = True
        self.depth = 0
        self.request_switch = False

    @contextmanager
    def work(self):
        admitted = self.depth > 0 or self.active
        if admitted:
            self.depth += 1
        try:
            yield admitted
        finally:
            if admitted:
                self.depth -= 1
                if self.depth == 0 and self.request_switch:
                    self.active = False
                    self.request_switch = False


class FakeSecrets:
    def get(self, key):
        if key != "asset:2":
            raise AssertionError("unexpected secret identifier")
        return "offline-test-secret"


class OfflineAPI:
    def __init__(self, case):
        self.case = case
        self.calls = []
        self.writes = []
        self.records = []
        self.fields = [{"field_name": name, "field_id": f"fld{index}", "type": kind,
                        "property": {"options": [{"name": sync.FIXED_SELECTS[name]}]} if name in sync.FIXED_SELECTS else {}}
                       for index, (name, kind) in enumerate(sync.FIELD_TYPES.items())]
        self.node = {"obj_type": "bitable", "obj_token": sync.BASE_TOKEN}
        self.wiki_denied = False
        self.read_errors = 0
        self.search_override = None
        self.fields_override = None
        self.write_failure = ""
        self.after_fields = None
        self.after_search = None
        self.during_write = None
        self.switch_during_write = False

    def bot(self, app_id, secret):
        api = self

        class Bot(FeishuBot):
            def _raw(self, method, path, payload=None, token=""):
                return api.raw(method, path, payload)

        return Bot(app_id, secret)

    def raw(self, method, path, payload):
        self.case.assertGreater(self.case.gate.depth, 0, "every network operation must hold active_work")
        self.calls.append((method, path, copy.deepcopy(payload)))
        if path.startswith("/auth/"):
            return {"code": 0, "tenant_access_token": "offline-token", "expire": 7200}
        if path.startswith("/wiki/"):
            if self.wiki_denied:
                raise FeishuError("offline wiki permission denied")
            return {"code": 0, "data": {"node": self.node}}
        if self.read_errors and ("/fields" in path or "/search" in path):
            self.read_errors -= 1
            raise FeishuError("offline read failure")
        if "/fields" in path:
            if self.after_fields:
                self.after_fields()
            data = self.fields_override if self.fields_override is not None else {"items": self.fields, "has_more": False}
            return {"code": 0, "data": copy.deepcopy(data)}
        if "/search" in path:
            self.case.assertEqual(payload["filter"]["conditions"][0]["operator"], "is")
            self.case.assertIn(payload["field_names"], [list(sync.WRITABLE_FIELDS),
                                                      [*sync.WRITABLE_FIELDS, sync.NICKNAME_FIELD]])
            key = payload["filter"]["conditions"][0]["value"][0]
            records = [copy.deepcopy(record) for record in self.records if sync._text_cell(record["fields"].get("客户Key")) == key]
            data = self.search_override if self.search_override is not None else {"items": records, "has_more": False, "total": len(records)}
            if self.after_search:
                self.after_search()
            return {"code": 0, "data": copy.deepcopy(data)}
        self.case.assertTrue(path.startswith(f"/bitable/v1/apps/{sync.BASE_TOKEN}/tables/{sync.TABLE_ID}/records"))
        self.case.assertIn(method, ("POST", "PUT"))
        checkpoint = self.case.db.query_one("SELECT * FROM new_friend_table_outbox WHERE status='sending'")
        self.case.assertIsNotNone(checkpoint, "external write must follow a committed checkpoint")
        fields = copy.deepcopy(payload["fields"])
        self.case.assertEqual(json.loads(checkpoint["fields_json"]), fields)
        self.case.assertLessEqual(set(fields), set(sync.FIELD_TYPES))
        for name in sync.FIXED_SELECTS:
            if name in fields:
                self.case.assertIsInstance(fields[name], str, "App API single-select must use a string")
        self.case.assertIs(type(fields["建联日"]), int)
        self.writes.append((method, copy.deepcopy(fields)))
        if self.during_write:
            self.during_write()
        if self.switch_during_write:
            self.case.gate.request_switch = True
        if self.write_failure == "before_commit":
            raise FeishuError("offline timeout before response")
        if method == "POST":
            record = {"record_id": f"rec{len(self.records) + 1}", "fields": fields}
            self.records.append(record)
        else:
            record_id = path.rsplit("/", 1)[1]
            record = next(item for item in self.records if item["record_id"] == record_id)
            record["fields"].update(fields)
        if self.write_failure == "after_commit":
            raise FeishuError("offline response lost after commit")
        return {"code": 0, "data": {"record": copy.deepcopy(record)}}


class NewFriendSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Database(Path(self.temp.name) / "test.sqlite3")
        self.gate = ActiveGate()
        self.patch = patch.object(sync, "active_work", self.gate.work)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.url = f"https://example.feishu.cn/base/{sync.BASE_TOKEN}?table={sync.TABLE_ID}"
        self.config = {"settingNewFriend": True, "newFriendTableId": 1, "newFriendTableUrl": self.url, "newFriendTableBot": 2}
        self.first = datetime(2026, 12, 22, 16, 1, tzinfo=timezone.utc).timestamp()
        self.now = self.first + 10
        self.midnight = int(datetime(2026, 12, 23, tzinfo=sync.BEIJING).timestamp() * 1000)
        with self.db.connection() as connection:
            connection.executescript("""
                CREATE TABLE assets(id INTEGER PRIMARY KEY,kind TEXT,config TEXT);
                CREATE TABLE workspaces(id INTEGER PRIMARY KEY,settings TEXT);
                CREATE TABLE accounts(id INTEGER PRIMARY KEY,node_ip TEXT,client_id INTEGER,http_port INTEGER,
                    user_id TEXT,username TEXT);
                CREATE TABLE workspace_accounts(account_id INTEGER PRIMARY KEY,workspace_id INTEGER);
                CREATE TABLE new_friend_sessions(session_key TEXT PRIMARY KEY,workspace_id INTEGER,account_id INTEGER,
                    peer_id TEXT,created_at REAL,config_json TEXT);
                """ + sync.SCHEMA)
            connection.execute("INSERT INTO assets VALUES(1,'table',?)", (json.dumps({"url": self.url}),))
            connection.execute("INSERT INTO assets VALUES(2,'feishu',?)", (json.dumps({"appId": "offline-app"}),))
            connection.execute("INSERT INTO workspaces VALUES(1,?)", (json.dumps(self.config),))
        self.api = OfflineAPI(self)
        self.nickname = ""
        self.nickname_error = None
        self.nickname_calls = []
        self.session = self.save_session()

    def save_session(self, account=1, peer="1688800000001", created_at=None):
        session = {"session_key": f"{account}:{peer}", "workspace_id": 1, "account_id": account, "peer_id": peer,
                   "created_at": self.first if created_at is None else created_at, "config_json": json.dumps(self.config)}
        with self.db.connection() as connection:
            connection.execute("INSERT OR REPLACE INTO accounts VALUES(?,?,?,?,?,?)",
                               (account, f"offline-node-{account}", account + 2, 18161, f"16888999999{account}", "测试账号"))
            connection.execute("INSERT OR REPLACE INTO workspace_accounts VALUES(?,1)", (account,))
            connection.execute("INSERT OR REPLACE INTO new_friend_sessions VALUES(?,?,?,?,?,?)",
                               tuple(session[key] for key in ("session_key", "workspace_id", "account_id", "peer_id", "created_at", "config_json")))
        return session

    def enqueue(self, session=None, group=None):
        session = session or self.session
        with self.db.transaction() as connection:
            if group is None:
                return sync.enqueue_contact(connection, session, self.now)
            return sync.enqueue_group(connection, session, group, self.now)

    def lookup_nickname(self, account, peer):
        self.assertGreater(self.gate.depth, 0, "nickname lookup must hold active_work")
        self.nickname_calls.append((copy.deepcopy(account), peer))
        if self.nickname_error:
            raise self.nickname_error
        return self.nickname

    def process(self, now=None, *, nickname_lookup=None):
        return sync.process_once(self.db, FakeSecrets(), now=self.now if now is None else now,
                                 bot_factory=self.api.bot, nickname_lookup=nickname_lookup or self.lookup_nickname)

    def rows(self):
        return [dict(row) for row in self.db.query_all("SELECT * FROM new_friend_table_outbox ORDER BY id")]

    def test_transactional_registration_and_first_beijing_date(self):
        with self.assertRaises(RuntimeError):
            with self.db.transaction() as connection:
                sync.enqueue_contact(connection, self.session, self.now)
                raise RuntimeError("rollback registration")
        self.assertEqual(self.rows(), [])
        self.enqueue()
        self.enqueue()
        self.enqueue(group={"group_id": "R:real-group", "member_confirmed": False})
        rows = self.rows()
        self.assertEqual([row["stage"] for row in rows], ["contact", "group"])
        self.assertEqual([json.loads(row["fields_json"])["建联日"] for row in rows], [self.midnight, self.midnight])
        self.assertEqual(rows[0]["binding_json"], rows[1]["binding_json"])
        self.assertEqual(self.api.calls, [])

    def test_minimum_session_snapshot_needs_only_three_binding_keys(self):
        self.session["config_json"] = json.dumps({key: value for key, value in self.config.items() if key != "settingNewFriend"})
        self.db.execute("UPDATE new_friend_sessions SET config_json=?", (self.session["config_json"],))
        self.enqueue()
        self.process()
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.assertEqual(len(self.api.writes), 1)

    def test_group_rejects_simulation_and_invalid_ids(self):
        for result in (None, {}, {"group_id": "R:good", "simulated": True}, {"group_id": "R:"},
                       {"group_id": "conv_internal"}, {"group_id": "R:has space"}, {"group_id": "R:a\u200b"}):
            with self.subTest(result=result):
                self.assertIsNone(self.enqueue(group=result or {}))
        self.assertEqual(self.rows(), [])
        self.enqueue(group={"group_id": "R:real-group", "member_confirmed": False})
        self.assertEqual(self.rows()[0]["stage"], "group")

    def test_two_stages_preserve_other_columns_and_use_app_values(self):
        self.enqueue()
        self.enqueue(group={"group_id": "R:real-group", "member_confirmed": False})
        self.assertTrue(self.process())
        self.api.records[0]["fields"].update({"人工备注": "人工填写", "负责人": "其他同事"})
        self.assertTrue(self.process(self.now + 86400))
        self.assertEqual([method for method, _ in self.api.writes], ["POST", "PUT"])
        self.assertEqual(set(self.api.writes[0][1]), set(sync.WRITABLE_FIELDS[:3]))
        self.assertEqual(self.api.writes[1][1], {"客户Key": self.session["peer_id"], "是否建联": sync.CONTACT_STATUS,
                         "建联日": self.midnight, "群id": "R:real-group", "负责企微id": sync.OWNER_ID, "负责企微": sync.OWNER_NAME})
        self.assertEqual(self.api.records[0]["fields"]["人工备注"], "人工填写")
        self.assertEqual(self.api.records[0]["fields"]["负责人"], "其他同事")
        self.assertEqual([row["status"] for row in self.rows()], ["synced", "synced"])

    def test_raw_nickname_is_optional_fourth_and_seventh_field(self):
        self.nickname = "客户原始昵称"
        self.enqueue()
        self.enqueue(group={"group_id": "R:real-group"})
        before = self.rows()
        self.process()
        self.api.records[0]["fields"]["人工备注"] = "保留"
        self.process(self.now + 86400)
        self.assertEqual([len(fields) for _, fields in self.api.writes], [4, 7])
        for row, previous in zip(self.rows(), before):
            fields = json.loads(row["fields_json"])
            self.assertEqual(fields[sync.NICKNAME_FIELD], self.nickname)
            self.assertEqual(fields["建联日"], self.midnight)
            self.assertEqual(row["binding_json"], previous["binding_json"])
            self.assertEqual(row["status"], "synced")
        self.assertEqual(self.api.records[0]["fields"]["人工备注"], "保留")
        self.assertEqual(self.api.records[0]["fields"]["负责企微id"], sync.OWNER_ID)
        self.assertEqual(len(self.nickname_calls), 2)

    def test_group_can_fill_nickname_missing_or_failed_during_contact(self):
        for failure in (None, RuntimeError("offline nickname failure")):
            with self.subTest(failure=failure):
                self.db.execute("DELETE FROM new_friend_table_outbox")
                self.api = OfflineAPI(self)
                self.nickname, self.nickname_error = "", failure
                self.enqueue()
                self.enqueue(group={"group_id": "R:real-group"})
                self.process()
                self.assertNotIn(sync.NICKNAME_FIELD, self.api.writes[0][1])
                self.assertEqual(self.rows()[0]["status"], "synced")
                self.nickname, self.nickname_error = "稍后查到的昵称", None
                self.process()
                self.assertEqual(self.api.writes[1][1][sync.NICKNAME_FIELD], self.nickname)
                self.assertEqual([row["status"] for row in self.rows()], ["synced", "synced"])

    def test_empty_id_and_placeholder_never_clear_existing_nickname(self):
        own = self.db.query_one("SELECT * FROM accounts WHERE id=1")
        for name in ("", " ", self.session["peer_id"], own["user_id"], own["username"], "未知用户", "无昵称",
                     "unknown", "[客户]", "S:123_456", {"nickname": "非文本"}):
            with self.subTest(name=name):
                self.db.execute("DELETE FROM new_friend_table_outbox")
                self.api = OfflineAPI(self)
                self.api.records = [{"record_id": "recExisting", "fields": {
                    "客户Key": self.session["peer_id"], sync.NICKNAME_FIELD: "已有真实昵称"}}]
                self.nickname = name
                self.enqueue()
                self.process()
                self.assertNotIn(sync.NICKNAME_FIELD, self.api.writes[0][1])
                self.assertNotIn(sync.NICKNAME_FIELD, json.loads(self.rows()[0]["fields_json"]))
                self.assertEqual(self.api.records[0]["fields"][sync.NICKNAME_FIELD], "已有真实昵称")

    def test_nickname_lookup_uses_current_session_account_endpoint(self):
        self.enqueue()
        self.db.execute("UPDATE accounts SET node_ip='offline-moved',client_id=17,http_port=19160 WHERE id=1")
        self.nickname = "原始昵称"
        self.process()
        account, peer = self.nickname_calls[0]
        self.assertEqual((account["id"], account["node_ip"], account["client_id"], account["http_port"]),
                         (self.session["account_id"], "offline-moved", 17, 19160))
        self.assertEqual(peer, self.session["peer_id"])

    def test_invalidated_run_after_nickname_lookup_cannot_write(self):
        self.enqueue()
        before = self.rows()[0]["fields_json"]
        def moved(account, peer):
            self.assertGreater(self.gate.depth, 0)
            self.db.execute("UPDATE workspace_accounts SET workspace_id=2")
            return "迟到昵称"
        self.process(nickname_lookup=moved)
        self.assertEqual(self.rows()[0]["status"], "cancelled")
        self.assertEqual(self.rows()[0]["fields_json"], before)
        self.assertEqual(self.api.calls, [])

    def test_account_location_change_discards_late_nickname(self):
        self.enqueue()
        def moved(account, peer):
            self.db.execute("UPDATE accounts SET node_ip='offline-new-location' WHERE id=1")
            return "迟到昵称"
        self.process(nickname_lookup=moved)
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.assertNotIn(sync.NICKNAME_FIELD, self.api.writes[0][1])

    def test_nickname_schema_missing_renamed_wrong_type_and_duplicate_stop_write(self):
        original = copy.deepcopy(self.api.fields)
        for error in ("missing", "renamed", "type", "duplicate", "same_field_id"):
            with self.subTest(error=error):
                self.db.execute("DELETE FROM new_friend_table_outbox")
                self.api = OfflineAPI(self)
                self.api.fields = copy.deepcopy(original)
                column = next(item for item in self.api.fields if item["field_name"] == sync.NICKNAME_FIELD)
                if error == "missing":
                    self.api.fields.remove(column)
                elif error == "renamed":
                    column["field_name"] = "客户昵称"
                elif error == "type":
                    column["type"] = 3
                elif error == "duplicate":
                    self.api.fields.append({**column, "field_id": "fldDuplicate"})
                else:
                    column["field_id"] = self.api.fields[0]["field_id"]
                self.nickname = "原始昵称"
                self.enqueue()
                self.process()
                self.assertEqual(self.rows()[0]["status"], "failed")
                self.assertEqual(self.rows()[0]["last_error"], sync.ERRORS["nickname_schema"])
                self.assertEqual(self.api.writes, [])
                self.assertFalse(any(method in ("PUT", "PATCH") or path.endswith("/fields") and method == "POST"
                                     for method, path, _ in self.api.calls))

    def test_unknown_write_confirms_frozen_nickname_without_lookup_or_rewrite(self):
        for stage in ("contact", "group"):
            with self.subTest(stage=stage):
                self.db.execute("DELETE FROM new_friend_table_outbox")
                self.api = OfflineAPI(self)
                self.nickname_calls.clear()
                self.nickname = "提交时原始昵称"
                self.enqueue(group={"group_id": "R:real-group"}) if stage == "group" else self.enqueue()
                self.api.write_failure = "after_commit"
                self.process()
                row = self.rows()[0]
                self.assertEqual(row["status"], "waiting_confirmation")
                frozen = row["fields_json"]
                self.assertEqual(json.loads(frozen)[sync.NICKNAME_FIELD], self.nickname)
                self.nickname = "后来更改的昵称"
                sync.recover(self.db)
                self.process(self.now + 60)
                self.assertEqual(self.rows()[0]["status"], "synced")
                self.assertEqual(self.rows()[0]["fields_json"], frozen)
                self.assertEqual(len(self.nickname_calls), 1)
                self.assertEqual(len(self.api.writes), 1)

    def test_unknown_write_requires_original_frozen_nickname_for_confirmation(self):
        self.nickname = "已冻结昵称"
        self.enqueue()
        self.api.write_failure = "before_commit"
        self.process()
        frozen = self.rows()[0]["fields_json"]
        fields = json.loads(frozen)
        self.api.records = [{"record_id": "recManual", "fields": {**fields, sync.NICKNAME_FIELD: "另一个昵称"}}]
        self.nickname = "另一个昵称"
        self.process(self.now + 60)
        self.assertEqual(self.rows()[0]["status"], "waiting_confirmation")
        self.assertEqual(self.rows()[0]["fields_json"], frozen)
        self.api.records[0]["fields"][sync.NICKNAME_FIELD] = [{"text": "已冻结昵称"}]
        self.process(self.now + 120)
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(len(self.nickname_calls), 1)

    def test_old_sending_snapshots_recover_without_nickname_schema_or_enrichment(self):
        for stage in ("contact", "group"):
            for schema in ("missing", "wrong_type"):
                with self.subTest(stage=stage, schema=schema):
                    self.db.execute("DELETE FROM new_friend_table_outbox")
                    self.api = OfflineAPI(self)
                    column = next(item for item in self.api.fields if item["field_name"] == sync.NICKNAME_FIELD)
                    if schema == "missing":
                        self.api.fields.remove(column)
                    else:
                        column["type"] = 3
                    self.nickname_calls.clear()
                    self.nickname = "新查到但不能加入旧快照"
                    self.enqueue(group={"group_id": "R:old-group"}) if stage == "group" else self.enqueue()
                    row = sync._claim(self.db, self.now)
                    with self.gate.work():
                        sync._begin_write(self.db, row, "", self.now)
                    fields = json.loads(row["fields_json"])
                    self.assertEqual(len(fields), 6 if stage == "group" else 3)
                    self.api.records = [{"record_id": "recOldCommitted", "fields": fields}]
                    sync.recover(self.db)
                    self.process()
                    self.assertEqual(self.rows()[0]["status"], "synced")
                    self.assertEqual(self.rows()[0]["fields_json"], row["fields_json"])
                    self.assertEqual(self.nickname_calls, [])
                    self.assertEqual(self.api.writes, [])
                    self.assertTrue(all(sync.NICKNAME_FIELD not in payload["field_names"]
                                        for _, path, payload in self.api.calls if "/search" in path))

    def test_old_pending_shapes_continue_when_nickname_is_unavailable_and_column_missing(self):
        self.api.fields = [item for item in self.api.fields if item["field_name"] != sync.NICKNAME_FIELD]
        self.enqueue()
        self.enqueue(group={"group_id": "R:real-group"})
        self.process()
        self.process()
        self.assertEqual([len(fields) for _, fields in self.api.writes], [3, 6])
        self.assertEqual([row["status"] for row in self.rows()], ["synced", "synced"])

    def test_synced_history_is_not_replayed_when_nickname_becomes_available(self):
        self.enqueue()
        self.process()
        before = self.rows()
        self.nickname = "后来才有的昵称"
        self.assertFalse(self.process(self.now + 86400))
        self.assertEqual(self.rows(), before)
        self.assertEqual(len(self.nickname_calls), 1)
        self.assertEqual(len(self.api.writes), 1)

    def test_exact_key_updates_existing_record(self):
        self.api.records = [{"record_id": "recExisting", "fields": {"客户Key": self.session["peer_id"], "人工备注": "保留"}}]
        self.enqueue()
        self.process()
        self.assertEqual([method for method, _ in self.api.writes], ["PUT"])
        self.assertEqual(self.rows()[0]["record_id"], "recExisting")
        self.assertEqual(self.api.records[0]["fields"]["人工备注"], "保留")

    def test_duplicate_and_incomplete_search_never_write(self):
        self.enqueue()
        record = {"record_id": "recOne", "fields": {"客户Key": self.session["peer_id"]}}
        for data in ({"items": [record, {**record, "record_id": "recTwo"}], "has_more": False},
                     {"items": [], "has_more": True, "page_token": "next"},
                     {"items": [], "has_more": False, "total": 1}, {"items": []}):
            with self.subTest(data=data):
                self.db.execute("UPDATE new_friend_table_outbox SET status='pending',next_attempt_at=0")
                self.api.search_override = data
                self.process()
                self.assertEqual(self.rows()[0]["status"], "failed")
        self.assertEqual(self.api.writes, [])

    def test_contact_failure_stops_same_round_group_but_allows_fixed_new_round(self):
        for failure in ("schema", "duplicate_customer_key"):
            for group_already_queued in (True, False):
                with self.subTest(failure=failure, group_already_queued=group_already_queued):
                    self.db.execute("DELETE FROM new_friend_table_outbox")
                    self.api = OfflineAPI(self)
                    original_fields = copy.deepcopy(self.api.fields)
                    self.session = self.save_session()
                    self.enqueue()
                    if group_already_queued:
                        self.enqueue(group={"group_id": "R:old-round"})
                    if failure == "schema":
                        self.api.fields[1]["type"] = 4
                    else:
                        self.api.records = [{"record_id": record_id, "fields": {"客户Key": self.session["peer_id"]}}
                                            for record_id in ("recDuplicateOne", "recDuplicateTwo")]
                    self.process()
                    if not group_already_queued:
                        self.enqueue(group={"group_id": "R:old-round"})
                    self.assertEqual([row["status"] for row in self.rows()], ["failed", "failed"])
                    self.assertEqual([row["last_error"] for row in self.rows()], [sync.ERRORS[failure]] * 2)
                    self.assertEqual(self.api.writes, [])
                    self.api.fields, self.api.records = original_fields, []
                    call_count = len(self.api.calls)
                    self.assertFalse(self.process(self.now + 60))
                    self.assertEqual(len(self.api.calls), call_count)
                    self.session = self.save_session(created_at=self.first + 120)
                    self.enqueue()
                    self.enqueue(group={"group_id": "R:new-round"})
                    self.process(self.now + 120)
                    self.process(self.now + 120)
                    self.assertEqual([row["status"] for row in self.rows()], ["failed", "failed", "synced", "synced"])
                    self.assertEqual([method for method, _ in self.api.writes], ["POST", "PUT"])
                    self.assertEqual(self.api.records[0]["fields"]["群id"], "R:new-round")

    def test_failure_propagation_requires_current_claim_and_final_failed_status(self):
        for status in ("failed", "needs_review"):
            with self.subTest(status=status):
                self.db.execute("DELETE FROM new_friend_table_outbox")
                self.enqueue()
                self.enqueue(group={"group_id": "R:real-group"})
                row = sync._claim(self.db, self.now)
                token = "newer-claim" if status == "failed" else row["claim_token"]
                self.db.execute("UPDATE new_friend_table_outbox SET status=?,claim_token=?,last_error=? WHERE id=?",
                                (status, token, "保留当前错误", row["id"]))
                before = self.rows()
                sync._finish(self.db, row, "failed", self.now, error="schema")
                self.assertEqual(self.rows()[0]["status"], status)
                self.assertEqual(self.rows()[0]["last_error"], "保留当前错误")
                self.assertEqual(self.rows()[1], before[1])
                if status == "failed":
                    self.assertEqual(self.rows(), before)

    def test_failure_propagation_never_overwrites_sending_or_unknown_group(self):
        for status in ("sending", "waiting_confirmation"):
            with self.subTest(status=status):
                self.db.execute("DELETE FROM new_friend_table_outbox")
                self.enqueue()
                self.enqueue(group={"group_id": "R:real-group"})
                row = sync._claim(self.db, self.now)
                self.db.execute("UPDATE new_friend_table_outbox SET status=?,last_error=? WHERE event_seq=2",
                                (status, "保留群阶段结果",))
                before = self.rows()[1]
                sync._finish(self.db, row, "failed", self.now, error="schema")
                self.assertEqual(self.rows()[0]["status"], "failed")
                self.assertEqual(self.rows()[1], before)

    def test_contact_and_group_failure_updates_rollback_together(self):
        self.enqueue()
        self.enqueue(group={"group_id": "R:real-group"})
        row = sync._claim(self.db, self.now)
        before = self.rows()
        self.db.execute("""CREATE TRIGGER reject_group_failure BEFORE UPDATE ON new_friend_table_outbox
            WHEN OLD.event_seq=2 AND NEW.status='failed'
            BEGIN SELECT RAISE(ABORT, 'offline propagation failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            sync._finish(self.db, row, "failed", self.now, error="schema")
        self.assertEqual(self.rows(), before)

    def test_schema_types_and_fixed_options_are_checked(self):
        self.enqueue()
        original = copy.deepcopy(self.api.fields)
        for name, field_type, options in (("是否建联", 4, [sync.CONTACT_STATUS]),
                                          ("负责企微id", 3, ["wrong-owner"]), ("建联日", 1, [])):
            with self.subTest(name=name):
                self.api.fields = copy.deepcopy(original)
                column = next(column for column in self.api.fields if column["field_name"] == name)
                column.update(type=field_type, property={"options": [{"name": value} for value in options]})
                self.db.execute("UPDATE new_friend_table_outbox SET status='pending',next_attempt_at=0")
                self.process()
                self.assertEqual(self.rows()[0]["status"], "failed")
        self.assertEqual(self.api.writes, [])

    def test_field_pagination_cannot_silently_truncate(self):
        self.enqueue()
        self.api.fields_override = {"items": self.api.fields, "has_more": True, "page_token": "repeat"}
        self.process()
        self.assertEqual(self.rows()[0]["status"], "failed")
        self.assertEqual(self.api.writes, [])
        self.assertEqual(sum("/fields" in path for _, path, _ in self.api.calls), 2)

    def test_source_wiki_without_wiki_permission_writes_known_customer_table(self):
        url = f"https://example.feishu.cn/wiki/Gdxkwmf7FiB6vCkrkkpcMJr8nvc?table={sync.TABLE_ID}"
        self.config["newFriendTableUrl"] = url
        self.db.execute("UPDATE assets SET config=? WHERE id=1", (json.dumps({"url": url}),))
        self.db.execute("UPDATE workspaces SET settings=? WHERE id=1", (json.dumps(self.config),))
        self.session = self.save_session()
        self.api.wiki_denied = True
        self.enqueue()
        self.enqueue(group={"group_id": "R:real-group"})
        self.process()
        self.process()
        self.assertEqual([row["status"] for row in self.rows()], ["synced", "synced"])
        self.assertEqual([method for method, _ in self.api.writes], ["POST", "PUT"])
        self.assertFalse(any(path.startswith("/wiki/") for _, path, _ in self.api.calls))
        table_paths = [path for _, path, _ in self.api.calls if path.startswith("/bitable/")]
        self.assertTrue(table_paths)
        self.assertTrue(all(path.startswith(f"/bitable/v1/apps/{sync.BASE_TOKEN}/tables/{sync.TABLE_ID}/")
                            for path in table_paths))

    def test_wiki_is_resolved_to_approved_base(self):
        url = f"https://example.feishu.cn/wiki/nodeToken?table={sync.TABLE_ID}"
        self.config["newFriendTableUrl"] = url
        self.db.execute("UPDATE assets SET config=? WHERE id=1", (json.dumps({"url": url}),))
        self.db.execute("UPDATE workspaces SET settings=? WHERE id=1", (json.dumps(self.config),))
        self.session = self.save_session()
        self.enqueue()
        self.process()
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.assertTrue(any("/wiki/" in path for _, path, _ in self.api.calls))
        self.assertFalse(any("/apps/nodeToken/" in path for _, path, _ in self.api.calls))
        self.assertEqual(len(self.api.writes), 1)

    def test_wiki_pointing_elsewhere_cannot_write(self):
        url = f"https://example.feishu.cn/wiki/nodeToken?table={sync.TABLE_ID}"
        self.config["newFriendTableUrl"] = url
        self.db.execute("UPDATE assets SET config=? WHERE id=1", (json.dumps({"url": url}),))
        self.db.execute("UPDATE workspaces SET settings=? WHERE id=1", (json.dumps(self.config),))
        self.session = self.save_session()
        self.api.node["obj_token"] = "someOtherBase"
        self.enqueue()
        self.process()
        self.assertEqual(self.rows()[0]["status"], "failed")
        self.assertEqual(self.api.writes, [])
        self.assertFalse(any("/bitable/" in path for _, path, _ in self.api.calls))

    def test_changed_workspace_switch_or_binding_stops_old_tasks(self):
        mutations = (
            ("UPDATE workspace_accounts SET workspace_id=2", ()),
            ("UPDATE assets SET config=? WHERE id=1", (json.dumps({"url": self.url.replace(sync.BASE_TOKEN, "anotherBase")}),)),
            ("UPDATE assets SET config=? WHERE id=2", (json.dumps({"appId": "anotherApp"}),)),
            ("UPDATE workspaces SET settings=?", (json.dumps({**self.config, "newFriendTableBot": 3}),)),
        )
        for sql, params in mutations:
            with self.subTest(sql=sql, params=params):
                self.db.execute("DELETE FROM new_friend_table_outbox")
                self.db.execute("UPDATE workspace_accounts SET workspace_id=1")
                self.db.execute("UPDATE workspaces SET settings=?", (json.dumps(self.config),))
                self.db.execute("UPDATE assets SET config=? WHERE id=1", (json.dumps({"url": self.url}),))
                self.db.execute("UPDATE assets SET config=? WHERE id=2", (json.dumps({"appId": "offline-app"}),))
                self.enqueue()
                binding = self.rows()[0]["binding_json"]
                self.db.execute(sql, params)
                self.process()
                self.assertEqual(self.rows()[0]["status"], "cancelled")
                self.assertEqual(self.rows()[0]["binding_json"], binding)
        self.assertEqual(self.api.calls, [])

    def test_disabled_switch_pauses_pending_and_same_binding_resumes(self):
        self.enqueue()
        self.db.execute("UPDATE workspaces SET settings=?", (json.dumps({**self.config, "settingNewFriend": False}),))
        self.process()
        self.assertEqual(self.rows()[0]["status"], "pending")
        self.assertEqual(self.rows()[0]["attempts"], 0)
        self.assertEqual(self.api.calls, [])
        self.db.execute("UPDATE workspaces SET settings=?", (json.dumps(self.config),))
        self.process(self.now + 30)
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.assertEqual(len(self.api.writes), 1)

    def test_disabled_switch_preserves_unknown_write_without_reads(self):
        self.enqueue()
        self.api.write_failure = "after_commit"
        self.process()
        attempts, calls = self.rows()[0]["attempts"], len(self.api.calls)
        self.db.execute("UPDATE workspaces SET settings=?", (json.dumps({**self.config, "settingNewFriend": False}),))
        self.process(self.now + 60)
        self.assertEqual(self.rows()[0]["status"], "waiting_confirmation")
        self.assertEqual(self.rows()[0]["attempts"], attempts)
        self.assertEqual(len(self.api.calls), calls)
        self.db.execute("UPDATE workspaces SET settings=?", (json.dumps(self.config),))
        self.process(self.now + 90)
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.assertEqual(len(self.api.writes), 1)

    def test_disabled_switch_does_not_hide_changed_binding(self):
        self.enqueue()
        changed = {**self.config, "settingNewFriend": False, "newFriendTableBot": 3}
        self.db.execute("UPDATE workspaces SET settings=?", (json.dumps(changed),))
        self.process()
        self.assertEqual(self.rows()[0]["status"], "cancelled")
        self.assertEqual(self.api.calls, [])

    def test_configuration_change_between_read_and_write_rechecked(self):
        self.enqueue()
        self.api.after_search = lambda: self.db.execute("UPDATE workspace_accounts SET workspace_id=2")
        self.process()
        self.assertEqual(self.rows()[0]["status"], "cancelled")
        self.assertEqual(self.api.writes, [])

    def test_unknown_create_is_read_back_without_duplicate_submission(self):
        self.enqueue()
        self.api.write_failure = "after_commit"
        self.process()
        self.assertEqual(self.rows()[0]["status"], "waiting_confirmation")
        sync.recover(self.db)
        self.process(self.now + 60)
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.assertEqual(len(self.api.records), 1)
        self.assertEqual(len(self.api.writes), 1)

    def test_unknown_update_is_read_back_without_repeat_put(self):
        self.api.records = [{"record_id": "recExisting", "fields": {"客户Key": self.session["peer_id"]}}]
        self.enqueue()
        self.api.write_failure = "before_commit"
        self.process()
        self.assertEqual(self.rows()[0]["record_id"], "recExisting")
        for index in range(sync.CONFIRM_ATTEMPTS):
            self.process(self.now + 60 * (index + 1))
        self.assertEqual(self.rows()[0]["status"], "needs_review")
        self.assertEqual([method for method, _ in self.api.writes], ["PUT"])

    def test_unknown_create_blocks_group_and_other_account_until_review(self):
        self.enqueue()
        self.enqueue(group={"group_id": "R:real-group"})
        other = self.save_session(account=2)
        self.enqueue(other)
        self.api.write_failure = "before_commit"
        self.process()
        for index in range(sync.CONFIRM_ATTEMPTS):
            self.process(self.now + 60 * (index + 1))
        self.assertEqual(self.rows()[0]["status"], "needs_review")
        self.assertFalse(self.process(self.now + 1000))
        self.assertEqual([row["status"] for row in self.rows()[1:]], ["pending", "pending"])
        self.assertEqual(len(self.api.writes), 1)

    def test_recover_checkpoint_without_response_only_reads(self):
        self.enqueue()
        row = sync._claim(self.db, self.now)
        with self.gate.work():
            sync._begin_write(self.db, row, "", self.now)
        self.api.records = [{"record_id": "recCommitted", "fields": json.loads(row["fields_json"])}]
        sync.recover(self.db)
        self.process()
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.assertEqual(self.rows()[0]["record_id"], "recCommitted")
        self.assertEqual(self.api.writes, [])

    def test_cross_account_claims_serialize_by_target_and_peer(self):
        self.enqueue()
        other = self.save_session(account=2)
        self.enqueue(other)
        first = sync._claim(self.db, self.now)
        self.assertIsNotNone(first)
        self.assertIsNone(sync._claim(self.db, self.now))
        sync.recover(self.db)
        self.process()
        self.process()
        self.assertEqual([row["status"] for row in self.rows()], ["synced", "synced"])
        self.assertEqual(len(self.api.writes), 1)

    def test_read_failure_keeps_safe_retry_backoff(self):
        self.enqueue()
        self.api.read_errors = 1
        self.process()
        row = self.rows()[0]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["next_attempt_at"], self.now + 30)
        self.assertFalse(self.process(self.now + 1))
        self.process(self.now + 30)
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.assertEqual(len(self.api.writes), 1)

    def test_switch_between_requests_invalidates_old_claim(self):
        self.enqueue()
        self.api.after_fields = lambda: setattr(self.gate, "active", False)
        self.process()
        self.assertEqual(self.rows()[0]["status"], "processing")
        self.assertEqual(self.api.writes, [])
        before = self.rows()
        self.assertFalse(self.process())
        sync.recover(self.db)
        self.assertEqual(self.rows(), before)
        self.gate.active = True
        sync.recover(self.db)
        self.api.after_fields = None
        self.process()
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.assertEqual(len(self.api.writes), 1)

    def test_switch_waits_for_checkpoint_write_and_finish(self):
        self.enqueue()
        self.api.switch_during_write = True
        self.process()
        self.assertFalse(self.gate.active)
        self.assertEqual(self.rows()[0]["status"], "synced")
        self.gate.active = True
        sync.recover(self.db)
        self.assertFalse(self.process())
        self.assertEqual(len(self.api.writes), 1)

    def test_reviewed_cancel_releases_idle_waiting_confirmation(self):
        self.enqueue()
        self.api.write_failure = "before_commit"
        self.process()
        self.assertEqual(self.rows()[0]["status"], "waiting_confirmation")
        other = self.save_session(account=2)
        self.enqueue(other)
        self.assertFalse(self.process(self.now + 1))
        with self.db.transaction() as connection:
            sync.cancel_run(connection, self.session["session_key"], self.session["created_at"], self.now, reviewed=True)
        self.assertEqual(self.rows()[0]["status"], "cancelled")
        self.api.write_failure = ""
        self.process(self.now + 1)
        self.assertEqual([row["status"] for row in self.rows()], ["cancelled", "synced"])
        self.assertEqual(len(self.api.records), 1)

    def test_reviewed_cancel_releases_idle_review_after_source_session_deleted(self):
        self.enqueue()
        self.api.write_failure = "before_commit"
        self.process()
        with self.db.transaction() as connection:
            sync.cancel_run(connection, self.session["session_key"], self.session["created_at"], self.now)
            connection.execute("DELETE FROM new_friend_sessions WHERE session_key=?", (self.session["session_key"],))
        self.assertEqual(self.rows()[0]["status"], "needs_review")
        with self.db.transaction() as connection:
            sync.cancel_run(connection, self.session["session_key"], self.session["created_at"], self.now, reviewed=True)
        self.assertEqual(self.rows()[0]["status"], "cancelled")
        other = self.save_session(account=2)
        self.enqueue(other)
        self.api.write_failure = ""
        self.process()
        self.assertEqual([row["status"] for row in self.rows()], ["cancelled", "synced"])

    def test_reviewed_cancel_cannot_release_inflight_sending_even_when_repeated(self):
        self.enqueue()
        other = self.save_session(account=2)
        self.enqueue(other)

        def review_while_sending():
            for _ in range(2):
                with self.db.transaction() as connection:
                    sync.cancel_run(connection, self.session["session_key"], self.session["created_at"], self.now, reviewed=True)
                self.assertEqual(self.rows()[0]["status"], "needs_review")
                self.assertTrue(self.rows()[0]["claim_token"])
                self.assertIsNone(sync._claim(self.db, self.now))

        self.api.during_write = review_while_sending
        self.process()
        self.assertEqual(self.rows()[0]["status"], "needs_review")
        self.assertEqual(self.rows()[0]["claim_token"], "")
        self.assertEqual(self.rows()[0]["record_id"], "rec1")
        self.assertFalse(self.process(self.now + 100))
        with self.db.transaction() as connection:
            sync.cancel_run(connection, self.session["session_key"], self.session["created_at"], self.now, reviewed=True)
        self.api.during_write = None
        self.process()
        self.assertEqual([row["status"] for row in self.rows()], ["cancelled", "synced"])
        self.assertEqual(len(self.api.writes), 1)

    def test_reviewed_cancel_cannot_release_claimed_confirmation(self):
        self.enqueue()
        self.api.write_failure = "before_commit"
        self.process()
        other = self.save_session(account=2)
        self.enqueue(other)

        def review_while_reading():
            with self.db.transaction() as connection:
                sync.cancel_run(connection, self.session["session_key"], self.session["created_at"], self.now, reviewed=True)
            self.assertEqual(self.rows()[0]["status"], "needs_review")
            self.assertTrue(self.rows()[0]["claim_token"])
            self.assertIsNone(sync._claim(self.db, self.now + 60))

        self.api.after_search = review_while_reading
        self.process(self.now + 60)
        self.assertEqual(self.rows()[0]["status"], "needs_review")
        self.assertEqual(self.rows()[0]["claim_token"], "")
        self.assertFalse(self.process(self.now + 1000))
        self.assertEqual(len(self.api.writes), 1)

    def test_recover_clears_cancelled_inflight_marker_without_releasing_review(self):
        self.enqueue()
        row = sync._claim(self.db, self.now)
        with self.gate.work():
            sync._begin_write(self.db, row, "", self.now)
        with self.db.transaction() as connection:
            sync.cancel_run(connection, self.session["session_key"], self.session["created_at"], self.now, reviewed=True)
        self.assertEqual(self.rows()[0]["status"], "needs_review")
        self.assertTrue(self.rows()[0]["claim_token"])
        sync.recover(self.db)
        self.assertEqual(self.rows()[0]["status"], "needs_review")
        self.assertEqual(self.rows()[0]["claim_token"], "")
        with self.db.transaction() as connection:
            sync.cancel_run(connection, self.session["session_key"], self.session["created_at"], self.now, reviewed=True)
        self.assertEqual(self.rows()[0]["status"], "cancelled")

    def test_cancel_preserves_uncertain_barrier(self):
        self.enqueue()
        self.enqueue(group={"group_id": "R:real-group"})
        self.api.write_failure = "before_commit"
        self.process()
        with self.db.transaction() as connection:
            sync.cancel_run(connection, self.session["session_key"], self.session["created_at"], self.now)
        self.assertEqual([row["status"] for row in self.rows()], ["needs_review", "cancelled"])
        other = self.save_session(account=2)
        self.enqueue(other)
        self.assertFalse(self.process(self.now + 1000))
        self.assertEqual(len(self.api.writes), 1)


if __name__ == "__main__":
    unittest.main()
