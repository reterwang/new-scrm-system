"""固定意图结果协议和分流归一化的纯离线回归。"""
import copy
import unittest

from server.new_friend_playbook import (
    DEMAND_FIELDS, branch_action, classify_result, normalize_classification,
)


class NewFriendIntentTests(unittest.TestCase):
    def classification(self, intent="E", **changes):
        value = {"intent": intent, "stop_contact": False, "is_refusal": False,
                 "group_attitude": "unknown", "reason": "客户明确表达", "concern": "",
                 "demand": {field: "" for field in DEMAND_FIELDS}}
        value.update(changes)
        return value

    def test_schema_accepts_boolean_finding_demand(self):
        for flag in (False, True):
            with self.subTest(flag=flag):
                value = self.classification(has_finding_demand=flag)
                self.assertEqual(classify_result(value), value)

    def test_schema_rejects_non_boolean_finding_demand(self):
        for flag in (None, 0, 1, "true", "false", [], {}):
            with self.subTest(flag=flag):
                with self.assertRaisesRegex(ValueError, "invalid_classification"):
                    classify_result(self.classification(has_finding_demand=flag))

    def test_schema_still_rejects_missing_and_extra_fields(self):
        for use_flag in (False, True):
            value = self.classification()
            if use_flag:
                value["has_finding_demand"] = True
            for mutation in ("missing", "extra"):
                with self.subTest(use_flag=use_flag, mutation=mutation):
                    malformed = copy.deepcopy(value)
                    if mutation == "missing":
                        malformed.pop("concern")
                    else:
                        malformed["action"] = "complete_group"
                    with self.assertRaisesRegex(ValueError, "invalid_classification"):
                        classify_result(malformed)

    def test_legacy_e_does_not_infer_finding_demand_from_attributes(self):
        value = self.classification()
        value["demand"].update(model="iPhone 15", condition="小花靓")
        result = classify_result(value)
        self.assertIs(result["has_finding_demand"], False)
        self.assertNotIn("has_finding_demand", value)
        normalized = normalize_classification("initial", result)
        self.assertEqual(normalized["demand"], value["demand"])
        self.assertEqual((normalized["intent"], branch_action("initial", normalized)), ("E", "handoff"))

    def test_legacy_non_e_branches_keep_their_actions(self):
        for intent in ("A", "B", "C", "D1", "D2"):
            with self.subTest(intent=intent):
                result = normalize_classification("initial", classify_result(self.classification(intent)))
                self.assertIs(result["has_finding_demand"], False)
                self.assertEqual(result["intent"], intent)
                self.assertEqual(branch_action("initial", result), "await_d2" if intent == "D2" else "complete_group")

    def test_initial_e_with_semantic_demand_uses_a_even_without_attributes(self):
        for condition in ("", "小花靓"):
            with self.subTest(condition=condition):
                value = self.classification(has_finding_demand=True,
                                            reason="只识别成色，未提供机型内存预算时间，信息不足转E")
                value["demand"]["condition"] = condition
                validated = classify_result(value)
                result = normalize_classification("initial", validated)
                self.assertEqual((result["intent"], branch_action("initial", result)), ("A", "complete_group"))
                self.assertIn("不完整需求依然采购", result["reason"])
                self.assertEqual(result["demand"], value["demand"])
                self.assertEqual(validated, value)

    def test_normalization_respects_phase_and_refusal(self):
        cases = (
            ("initial", "E", False, False, "unknown", "handoff"),
            ("initial", "D2", True, False, "unknown", "await_d2"),
            ("initial", "D2", True, True, "unknown", "await_d2"),
            ("d2_followup", "E", False, True, "unknown", "finish"),
            ("d2_followup", "E", False, True, "refuse", "stop_contact"),
            ("d2_followup", "E", False, True, "agree", "complete_group"),
            ("d2_followup", "D2", True, True, "agree", "stop_contact"),
        )
        for phase, intent, refusal, flag, attitude, action in cases:
            with self.subTest(phase=phase, intent=intent, refusal=refusal, flag=flag, attitude=attitude):
                value = classify_result(self.classification(
                    intent, is_refusal=refusal, has_finding_demand=flag, group_attitude=attitude))
                value["demand"]["model"] = "iPhone 15"
                result = normalize_classification(phase, value)
                self.assertEqual(result, value)
                self.assertEqual(branch_action(phase, result), action)


if __name__ == "__main__":
    unittest.main()
