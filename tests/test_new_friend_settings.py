"""新好友分组设置、资产引用和接口的隔离回归，不连接微灵或飞书。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class NewFriendSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = TemporaryDirectory(prefix="qimu-new-friend-settings-")
        cls.environment = patch.dict(os.environ, {
            "QIMU_DATA_DIR": str(Path(cls.root.name) / "runtime"),
            "QIMU_DEPLOY_DIR": str(Path(cls.root.name) / "deploy"),
            "QIMU_INSTANCE_ID": "",
        })
        cls.environment.start()
        from fastapi import HTTPException
        from server import assets_api, new_friend_api, settings
        from server.db import Database
        from server.secrets import SecretStore
        cls.assets, cls.api, cls.settings = assets_api, new_friend_api, settings
        cls.Database, cls.SecretStore = Database, SecretStore
        cls.HTTPException = HTTPException

    @classmethod
    def tearDownClass(cls):
        cls.environment.stop()
        cls.root.cleanup()

    def setUp(self):
        self.temp = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(self.temp.cleanup)
        self.network = patch("urllib.request.urlopen", side_effect=AssertionError("禁止真实网络调用"))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.db = self.Database(Path(self.temp.name) / "app.db")
        self.db.initialize(Path(__file__).resolve().parents[1] / "server/schema.sql")
        self.store = self.SecretStore(Path(self.temp.name) / "secrets.json")
        self.request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(db=self.db, secrets=self.store)))
        with self.db.transaction() as connection:
            connection.execute("INSERT INTO nodes (ip,created_at,last_seen_at) VALUES ('127.0.0.10',1,1)")
            for account_id in (10, 20):
                connection.execute(
                    "INSERT INTO accounts (id,node_ip,client_id,user_id,username,created_at,updated_at) "
                    "VALUES (?,'127.0.0.10',?,?,'测试账号',1,1)",
                    (account_id, account_id, f"own-{account_id}"))
                workspace_id = account_id // 10
                connection.execute("INSERT INTO workspaces (id,name,slug,settings,created_at) VALUES (?,?,?,'{}',1)",
                                   (workspace_id, f"分组{workspace_id}", f"test-{workspace_id}"))
                connection.execute("INSERT INTO workspace_accounts VALUES (?,?,1)", (account_id, workspace_id))
            for asset_id, kind, name, config in (
                    (1, "ai", "AI", {"baseUrl": "https://ai.invalid"}),
                    (2, "table", "客户表", {"url": "https://example.feishu.cn/base/WzxEb6xqzaMYAKsVIAmcsdkinid?table=tblA3VYjWdCD6lCH"}),
                    (3, "feishu", "林森炫的智能助手", {"appId": "cli_test"}),
                    (4, "feishu", "其他机器人", {"appId": "cli_other"})):
                connection.execute("INSERT INTO assets (id,kind,name,config,created_at) VALUES (?,?,?,?,1)",
                                   (asset_id, kind, name, json.dumps(config)))

    def enabled(self):
        return {"settingNewFriend": True, "newFriendAsset": 1, "newFriendTableId": 2, "newFriendTableBot": 3,
                "newFriendMembers": {"10": [{"userId": "staff-1", "name": "内部同事"}]}}

    def save(self, settings):
        return self.assets.update_workspace_settings(
            1, self.assets.WorkspaceSettingsUpdate(settings=settings), self.request)

    def test_settings_expose_connections_switch_members_and_group_greeting(self):
        result = self.settings.clean_settings(None)
        self.assertFalse(result["settingNewFriend"])
        self.assertEqual({key for key in result if key.startswith("newFriend")}, {
            "newFriendAsset", "newFriendMembers", "newFriendTableId", "newFriendTableUrl", "newFriendTableBot",
            "newFriendGroupGreeting", "newFriendResultBot", "newFriendResultChat",
        })
        self.assertEqual(result["newFriendResultBot"], 0)
        self.assertEqual(result["newFriendResultChat"], "")
        self.assertEqual(result["newFriendGroupGreeting"], self.settings.DEFAULT_NEW_FRIEND_GROUP_GREETING)
        self.assertEqual(result["newFriendGroupGreeting"], "咱们以后找货买货都在群里讨论哈~")
        result["newFriendMembers"]["10"] = []
        self.assertEqual(self.settings.clean_settings(None)["newFriendMembers"], {})

    def test_result_reminder_is_optional_and_independent_of_message_reminders(self):
        saved = self.save(self.enabled())
        self.assertTrue(saved["settingNewFriend"])
        self.assertEqual((saved["newFriendResultBot"], saved["newFriendResultChat"]), (0, ""))
        payload = {**self.enabled(), "newFriendResultBot": "4", "newFriendResultChat": " oc_shared "}
        saved = self.save(payload)
        self.assertFalse(saved["settingNotify"])
        self.assertEqual((saved["newFriendResultBot"], saved["newFriendResultChat"]), (4, "oc_shared"))
        self.assertEqual(self.assets.get_workspace_settings(1, self.request), saved)
        self.assertEqual(saved["newFriendGroupGreeting"], self.settings.DEFAULT_NEW_FRIEND_GROUP_GREETING)

    def test_enabled_result_reminder_requires_both_selections_and_a_feishu_bot(self):
        previous = self.save(self.enabled())
        for bot_id, chat_id, message in (
                (4, "", "飞书群"), (4, " \n", "飞书群"),
                (0, "oc_shared", "应用机器人"), (1, "oc_shared", "应用机器人"),
                (2, "oc_shared", "应用机器人"), (999, "oc_shared", "应用机器人")):
            payload = {**self.enabled(), "newFriendResultBot": bot_id, "newFriendResultChat": chat_id}
            with self.subTest(bot=bot_id, chat=chat_id):
                with self.assertRaises(self.HTTPException) as caught:
                    self.save(payload)
                self.assertEqual(caught.exception.status_code, 400)
                self.assertIn(message, caught.exception.detail)
                with self.assertRaises(self.HTTPException) as caught:
                    self.assets.create_template(self.assets.TemplateCreate(name="结果提醒", settings=payload), self.request)
                self.assertEqual(caught.exception.status_code, 400)
                self.assertIn(message, caught.exception.detail)
        self.assertEqual(self.assets.get_workspace_settings(1, self.request), previous)
        self.assertEqual(self.assets.list_templates(self.request)["items"], [])

    def test_disabled_result_reminder_drafts_survive_settings_and_templates(self):
        for bot_id, chat_id in ((4, ""), (0, "oc_shared"), (4, "oc_shared")):
            with self.subTest(bot=bot_id, chat=chat_id):
                payload = {"newFriendResultBot": bot_id, "newFriendResultChat": chat_id}
                saved = self.save(payload)
                self.assertFalse(saved["settingNewFriend"])
                self.assertEqual((saved["newFriendResultBot"], saved["newFriendResultChat"]), (bot_id, chat_id))
                self.assets.create_template(self.assets.TemplateCreate(name="提醒草稿", settings=payload), self.request)
                template = self.assets.list_templates(self.request)["items"][0]["settings"]
                self.assertEqual(self.save(template), saved)

    def test_asgi_result_reminder_shares_bot_and_group_with_other_features_and_templates(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.state.db, app.state.secrets = self.db, self.store
        app.include_router(self.assets.router)
        bot = SimpleNamespace(groups=Mock(return_value=[{"chatId": "oc_shared", "name": "共用飞书群"}]))
        payload = {**self.enabled(), "newFriendResultBot": 3, "newFriendResultChat": "oc_shared",
                   "settingNotify": True, "notifyAsset": 3, "notifyChat": "oc_shared", "notifyScope": ["private"]}
        url = "/api/workspaces/1/settings"
        with TestClient(app) as client, patch.object(self.assets, "feishu_bot_of", return_value=bot):
            self.assertEqual(client.get("/api/assets/3/feishu/groups").json(),
                             {"items": [{"chatId": "oc_shared", "name": "共用飞书群"}]})
            bot.groups.assert_called_once_with()
            response = client.put(url, json={"settings": payload})
            self.assertEqual(response.status_code, 200, response.text)
            saved = response.json()
            self.assertEqual((saved["newFriendResultBot"], saved["newFriendTableBot"], int(saved["notifyAsset"])), (3, 3, 3))
            self.assertEqual(saved["newFriendResultChat"], saved["notifyChat"])
            response = client.post("/api/setting-templates", json={"name": "共用结果提醒", "settings": saved})
            self.assertEqual(response.status_code, 201, response.text)
            template = client.get("/api/setting-templates").json()["items"][0]["settings"]
            self.assertEqual(template["newFriendResultBot"], 3)
            self.assertEqual(template["newFriendResultChat"], "oc_shared")
            self.assertEqual(client.put(url, json={"settings": template}).json(), saved)

    def test_greeting_only_defaults_when_missing_and_disabled_values_survive_round_trip(self):
        self.assertEqual(self.save({})["newFriendGroupGreeting"], self.settings.DEFAULT_NEW_FRIEND_GROUP_GREETING)
        for value, expected in ((None, ""), ("", ""), ("  \n\u3000", "  \n\u3000"), ("群" * 4001, "群" * 4001)):
            with self.subTest(value_type=type(value).__name__, length=len(expected)):
                payload = {"newFriendGroupGreeting": value}
                saved = self.save(payload)
                self.assertEqual(saved["newFriendGroupGreeting"], expected)
                self.assertEqual(self.assets.get_workspace_settings(1, self.request)["newFriendGroupGreeting"], expected)
                self.assets.create_template(self.assets.TemplateCreate(name="保留招呼语", settings=payload), self.request)
                template = self.assets.list_templates(self.request)["items"][0]
                self.assertEqual(template["settings"]["newFriendGroupGreeting"], expected)
                self.assertEqual(self.save(template["settings"])["newFriendGroupGreeting"], expected)

    def test_old_process_options_are_discarded_from_settings_and_templates(self):
        legacy = {
            "newFriendModel": "custom-model", "newFriendFirstMessage": "旧话术",
            "newFriendFollowupMinutes": 1, "newFriendD2WaitMinutes": 2,
            "newFriendIntentPrompt": "旧分类提示词", "newFriendReplyPrompt": "旧生成提示词",
            "newFriendBranchReferences": {"A": "旧分支话术"},
        }
        payload = {**self.enabled(), **legacy}
        payload["newFriendMembers"]["10"].append({"userId": " staff-1 ", "name": "同事更新"})
        saved = self.save(payload)
        self.assertTrue(set(legacy).isdisjoint(saved))
        self.assertEqual(saved["newFriendMembers"]["10"], [{"userId": "staff-1", "name": "同事更新"}])
        self.assets.create_template(self.assets.TemplateCreate(name="固定流程", settings=payload), self.request)
        self.assertTrue(set(legacy).isdisjoint(self.assets.list_templates(self.request)["items"][0]["settings"]))
        self.db.execute("UPDATE workspaces SET settings=? WHERE id=1", (json.dumps(payload),))
        self.assertTrue(set(legacy).isdisjoint(self.settings.load_settings(self.db, 1)))

    def test_save_resolves_table_asset_and_filters_other_workspace_accounts(self):
        payload = self.enabled()
        payload["newFriendTableUrl"] = "https://ignored.invalid"
        payload["newFriendMembers"]["20"] = [{"userId": "foreign", "name": "其他分组"}]
        payload["notifyOwners"] = {"10": "ou_existing"}
        saved = self.save(payload)
        self.assertEqual(set(saved["newFriendMembers"]), {"10"})
        self.assertEqual(saved["newFriendTableUrl"], "https://example.feishu.cn/base/WzxEb6xqzaMYAKsVIAmcsdkinid?table=tblA3VYjWdCD6lCH")
        self.assertEqual(saved["notifyOwners"], {"10": "ou_existing"})
        self.assertEqual(self.settings.load_settings(self.db, 1), saved)

    def test_enabled_requires_correct_assets_and_each_accounts_members(self):
        for change, message in (
                ({"newFriendAsset": 3}, "AI 服务"),
                ({"newFriendTableId": 0}, "飞书表"),
                ({"newFriendTableBot": 1}, "读写表"),
                ({"newFriendMembers": {"20": [{"userId": "staff", "name": "外组"}]}}, "固定成员"),
                ({"newFriendMembers": {"10": [{"userId": "own-10", "name": "自己"}]}}, "固定成员")):
            with self.subTest(change=change):
                with self.assertRaises(self.HTTPException) as caught:
                    self.save({**self.enabled(), **change})
                self.assertEqual(caught.exception.status_code, 400)
                self.assertIn(message, caught.exception.detail)
        self.assertEqual(self.db.query_one("SELECT settings FROM workspaces WHERE id=1")["settings"], "{}")

    def test_enabled_requires_original_customer_table_without_network_lookup(self):
        for url in (
                "https://example.feishu.cn/base/WzxEb6xqzaMYAKsVIAmcsdkinid?table=tblWrong",
                "https://example.feishu.cn/base/wrongBase?table=tblA3VYjWdCD6lCH",
                "https://example.feishu.cn/wiki/testWiki?table=tblWrong"):
            with self.subTest(url=url):
                self.db.execute("UPDATE assets SET config=? WHERE id=2", (json.dumps({"url": url}),))
                with self.assertRaises(self.HTTPException) as caught:
                    self.save(self.enabled())
                self.assertEqual(caught.exception.status_code, 400)
                self.assertIn("重新选择", caught.exception.detail)
        wiki = "https://example.feishu.cn/wiki/testWiki?table=tblA3VYjWdCD6lCH"
        self.db.execute("UPDATE assets SET config=? WHERE id=2", (json.dumps({"url": wiki}),))
        self.assertEqual(self.save(self.enabled())["newFriendTableUrl"], wiki)

    def test_disabled_settings_do_not_require_external_services(self):
        result = self.save({"newFriendMembers": {"20": [{"userId": "foreign", "name": "外组"}]}})
        self.assertFalse(result["settingNewFriend"])
        self.assertEqual(result["newFriendMembers"], {})

    def test_members_are_pruned_after_account_moves_without_rewriting_other_settings(self):
        raw = {"newFriendMembers": {"10": [{"userId": "staff", "name": "同事"}], "20": []},
               "notifyOwners": {"10": "ou_existing"}, "futureKey": {"preserve": True}}
        self.db.execute("UPDATE workspaces SET settings=? WHERE id=1", (json.dumps(raw),))
        self.settings.prune_new_friend_members(self.db, 1)
        first = json.loads(self.db.query_one("SELECT settings FROM workspaces WHERE id=1")["settings"])
        self.assertEqual(set(first["newFriendMembers"]), {"10"})
        self.db.execute("UPDATE workspace_accounts SET workspace_id=2 WHERE account_id=10")
        self.settings.prune_new_friend_members(self.db, 1)
        second = json.loads(self.db.query_one("SELECT settings FROM workspaces WHERE id=1")["settings"])
        self.assertEqual(second["newFriendMembers"], {})
        self.assertEqual(second["futureKey"], raw["futureKey"])
        self.assertEqual(second["notifyOwners"], raw["notifyOwners"])

    def test_workspace_and_template_references_protect_only_target_table_and_bots(self):
        saved = self.save({**self.enabled(), "newFriendResultBot": 4, "newFriendResultChat": "oc_result"})
        for asset_id in (2, 3, 4):
            with self.assertRaises(self.HTTPException):
                self.assets.delete_asset(asset_id, self.request)
        self.assets.create_template(self.assets.TemplateCreate(name="新好友模板", settings=saved), self.request)
        self.db.execute("UPDATE workspaces SET settings='{}'")
        template = self.assets.list_templates(self.request)["items"][0]
        self.assertEqual(template["settings"]["newFriendMembers"], saved["newFriendMembers"])
        for asset_id in (2, 3, 4):
            with self.assertRaises(self.HTTPException) as caught:
                self.assets.delete_asset(asset_id, self.request)
            self.assertIn("模板", caught.exception.detail)
        self.assets.delete_template(template["id"], self.request)
        for asset_id in (3, 4):
            self.assertEqual(self.assets.delete_asset(asset_id, self.request), {"ok": True})

    def test_result_bot_delete_protection_does_not_expand_other_bot_rules(self):
        references = {"notifyAsset": 4, "skuTableAsset": 4, "skuNotifyAsset": 4,
                      "tableSendFreeBot": 4, "tableSendServiceBot": 4}
        self.db.execute("UPDATE workspaces SET settings=? WHERE id=1", (json.dumps(references),))
        self.assets.create_template(self.assets.TemplateCreate(name="其他机器人引用", settings=references), self.request)
        self.assertEqual(self.assets.new_friend_bot_used_by(self.db, 4), [])
        self.assertEqual(self.assets.delete_asset(4, self.request), {"ok": True})

    def test_members_api_checks_ownership_and_reports_empty_or_failed_directory(self):
        with patch.object(self.api.new_friend_groups, "read_internal_contacts", return_value=[]) as read:
            with self.assertRaises(self.HTTPException) as caught:
                self.api.account_members(1, 20, self.request)
            self.assertEqual(caught.exception.status_code, 404)
            read.assert_not_called()
            self.assertEqual(self.api.account_members(1, 10, self.request), {"items": []})
            self.assertEqual(read.call_args.args[0]["id"], 10)
        error = self.api.new_friend_groups.GroupNotReady("directory_unavailable", "通讯录读取失败")
        with patch.object(self.api.new_friend_groups, "read_internal_contacts", side_effect=error):
            with self.assertRaises(self.HTTPException) as caught:
                self.api.account_members(1, 10, self.request)
            self.assertEqual(caught.exception.status_code, 502)
            self.assertIn("通讯录读取失败", caught.exception.detail)

    def test_asgi_greeting_validation_and_workspace_template_round_trip(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.state.db, app.state.secrets = self.db, self.store
        app.include_router(self.assets.router)
        url = "/api/workspaces/1/settings"
        with TestClient(app) as client:
            self.assertEqual(client.get(url).json()["newFriendGroupGreeting"], self.settings.DEFAULT_NEW_FRIEND_GROUP_GREETING)
            for greeting in ("  欢迎进群！\n有需求随时沟通。  ", "客" * 3999 + "\U0001f642"):
                payload = {**self.enabled(), "newFriendGroupGreeting": greeting}
                saved = client.put(url, json={"settings": payload})
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(saved.json()["newFriendGroupGreeting"], greeting)
                self.assertEqual(client.get(url).json()["newFriendGroupGreeting"], greeting)
                response = client.post("/api/setting-templates", json={"name": "招呼语模板", "settings": payload})
                self.assertEqual(response.status_code, 201, response.text)
                template = client.get("/api/setting-templates").json()["items"][0]["settings"]
                self.assertEqual(template["newFriendGroupGreeting"], greeting)
                self.assertEqual(client.put(url, json={"settings": template}).json()["newFriendGroupGreeting"], greeting)
            previous = client.get(url).json()
            for greeting, message in ((None, "需要填写"), ("", "需要填写"), (" \n\u3000", "需要填写"),
                                      ("\u0085\u001c", "需要填写"),
                                      ("客" * 4000 + "\U0001f642", "最多4000字")):
                with self.subTest(length=len(greeting or "")):
                    payload = {**self.enabled(), "newFriendGroupGreeting": greeting}
                    response = client.put(url, json={"settings": payload})
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertIn(message, response.json()["detail"])
                    response = client.post("/api/setting-templates", json={"name": "招呼语模板", "settings": payload})
                    self.assertEqual(response.status_code, 400, response.text)
                    self.assertIn(message, response.json()["detail"])
            self.assertEqual(client.get(url).json(), previous)
            self.assertEqual(client.get("/api/setting-templates").json()["items"][0]["settings"]["newFriendGroupGreeting"],
                             previous["newFriendGroupGreeting"])

    def test_asgi_routes_validate_queries_and_use_only_mocked_external_operations(self):
        import server
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.state.db, app.state.secrets = self.db, self.store
        app.include_router(self.assets.router)
        app.include_router(self.api.router)
        record = {"session_key": "session-1", "created_at": 123.25, "status": "done", "group_status": "unknown",
                  "group_error": "待核对", "greeting_status": "unknown", "greeting_error": "入群招呼语发送结果待核对",
                  "greeting_target": "R:new-group", "sync_status": "failed", "sync_error": "写表失败",
                  "requires_review": True, "can_clear": True}
        flow = SimpleNamespace(records=Mock(return_value={"items": [record], "total": 1}),
                               clear_record=Mock(return_value=False))
        with TestClient(app) as client, patch.object(server, "new_friend_flow", flow, create=True), \
                patch.object(self.api.new_friend_groups, "read_internal_contacts", return_value=[]) as contacts:
            response = client.put("/api/workspaces/1/settings", json={"settings": self.enabled()})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["newFriendTableId"], 2)
            self.assertEqual(client.get("/api/workspaces/1/new-friend/accounts/20/members").status_code, 404)
            contacts.assert_not_called()
            self.assertEqual(client.get("/api/workspaces/1/new-friend/accounts/10/members").json(), {"items": []})
            self.assertEqual(client.get("/api/workspaces/1/new-friend/records?limit=201").status_code, 422)
            self.assertEqual(client.get("/api/workspaces/1/new-friend/records?offset=-1").status_code, 422)
            self.assertEqual(client.get("/api/workspaces/999/new-friend/records").status_code, 404)
            response = client.get("/api/workspaces/1/new-friend/records?limit=20&offset=40")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["items"][0], record)
            flow.records.assert_called_once_with(self.db, 1, 20, 40)
            url = "/api/workspaces/1/new-friend/records/session-1"
            self.assertEqual(client.delete(url).status_code, 422)
            flow.records.reset_mock()
            response = client.delete(url + "?created_at=123.25")
            self.assertEqual(response.status_code, 409)
            self.assertIn("待人工核对", response.json()["detail"])
            flow.clear_record.assert_called_once_with(self.db, 1, "session-1", 123.25, reviewed=False)
            flow.records.assert_called_once_with(self.db, 1, 100, 0)
            record["can_clear"] = False
            flow.records.reset_mock()
            response = client.delete(url + "?created_at=123.25&reviewed=true")
            self.assertEqual(response.status_code, 409)
            self.assertIn("仍在处理中", response.json()["detail"])
            flow.clear_record.assert_called_with(self.db, 1, "session-1", 123.25, reviewed=True)
            flow.records.assert_called_once_with(self.db, 1, 100, 0)
            flow.clear_record.return_value = True
            flow.records.reset_mock()
            self.assertEqual(client.delete(url + "?created_at=123.25&reviewed=true").json(), {"ok": True})
            flow.clear_record.assert_called_with(self.db, 1, "session-1", 123.25, reviewed=True)
            flow.records.assert_not_called()
            self.assertEqual(client.delete(url + "?created_at=123.25&reviewed=false").json(), {"ok": True})
            flow.clear_record.assert_called_with(self.db, 1, "session-1", 123.25, reviewed=False)

    def test_asgi_result_reminder_statuses_pass_through_without_requiring_flow_review(self):
        import server
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        app = FastAPI()
        app.state.db, app.state.secrets = self.db, self.store
        app.include_router(self.api.router)
        record = {"session_key": "session-result", "created_at": 123.25, "status": "done",
                  "group_status": "confirmed", "sync_status": "synced", "requires_review": False,
                  "can_clear": True, "result_notify_status": "", "result_notify_error": ""}
        flow = SimpleNamespace(records=Mock(return_value={"items": [record], "total": 1}),
                               clear_record=Mock(return_value=True))
        with TestClient(app) as client, patch.object(server, "new_friend_flow", flow, create=True):
            for status in ("", "pending", "sending", "sent", "failed", "cancelled", "skipped", "needs_review"):
                with self.subTest(status=status):
                    error = "提醒结果待核对" if status == "needs_review" else "飞书发送失败" if status == "failed" else ""
                    record.update(result_notify_status=status, result_notify_error=error)
                    response = client.get("/api/workspaces/1/new-friend/records")
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["items"][0], record)
                    self.assertFalse(response.json()["items"][0]["requires_review"])
            response = client.delete("/api/workspaces/1/new-friend/records/session-result?created_at=123.25&reviewed=false")
            self.assertEqual(response.status_code, 200, response.text)
            flow.clear_record.assert_called_once_with(self.db, 1, "session-result", 123.25, reviewed=False)

    def test_record_api_preserves_distinct_statuses_and_passes_created_at(self):
        import server
        response = {"items": [{"session_key": "session-1", "created_at": 123.25, "status": "done",
                                "error": "", "group_status": "unknown", "group_error": "待核对",
                                "sync_status": "failed", "sync_error": "客户表同步失败"}], "total": 1}
        flow = SimpleNamespace(records=Mock(return_value=response), clear_record=Mock(return_value=True))
        with patch.object(server, "new_friend_flow", flow, create=True):
            self.assertIs(self.api.list_records(1, self.request, 20, 40), response)
            flow.records.assert_called_once_with(self.db, 1, 20, 40)
            self.assertEqual(self.api.delete_record(1, "session-1", self.request, 123.25, reviewed=False), {"ok": True})
            flow.clear_record.assert_called_once_with(self.db, 1, "session-1", 123.25, reviewed=False)
            self.assertEqual(self.api.delete_record(1, "session-1", self.request, 123.25, reviewed=True), {"ok": True})
            flow.clear_record.assert_called_with(self.db, 1, "session-1", 123.25, reviewed=True)
            flow.clear_record.return_value = False
            with self.assertRaises(self.HTTPException) as caught:
                self.api.delete_record(1, "session-1", self.request, 122.25, reviewed=False)
            self.assertEqual(caught.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
