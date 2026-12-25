"""纯数字品牌偏好只接受对应目录型号，不调用模型或写入业务数据。"""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server.sku.completion import FieldCompletionService
from server.sku.knowledge import ProductKnowledgeIndex
from server.sku.normalizer import ChatCompletionClient, Product
from server.sku.records import _mention_fields


def product(key, model, brand="苹果"):
    return Product(key=key, brand_id=brand, brand=brand, model_id=key, model=model, category="手机", series="合成系列",
                   names={"品牌名称": brand, "型号名称": model, "一级类目名称": "手机"},
                   attributes={"容量": {"128G", "256G"}},
                   sources=[{"file": "synthetic.xlsx", "sheet": "0", "row": 2}])


def interpreted(source, queries=(), hints=()):
    return {"source": source, "model_queries": list(queries), "brand_hints": list(hints),
            "attributes": [], "constraints": [], "variant_constraints": []}


class SkuNumericBrandTests(unittest.TestCase):
    def setUp(self):
        self.products = (product("18pro", "iPhone 18 Pro"), product("18pm", "iPhone 18 Pro Max"),
                         product("11", "iPhone 11"), product("xiaomi18", "小米 18", "小米"))
        catalog = Mock()
        catalog.refresh.side_effect = lambda _: (self.products, {"ready": True, "version": "synthetic", "schema": {}})
        self.service = FieldCompletionService(catalog)
        self.enterContext(patch("urllib.request.urlopen", side_effect=AssertionError("禁止真实模型和业务请求")))

    def generate(self, text, interpretation, proposals, normalized=None):
        interpret = Mock(return_value={"mentions": deepcopy(interpretation)})
        generate = Mock(return_value={
            "normalized_text": normalized or "\n".join(item["normalized_text"] for item in proposals),
            "mentions": deepcopy(proposals), "reason": "模型原始说明",
        })
        result = self.service.generate(text, directory="excel", interpret=interpret, generate=generate)
        self.assertIn(result["status"], ("completed", "unchanged"), result)
        self.assertEqual(result["original_text"], text)
        self.assertTrue(result["has_products"])
        self.assertEqual((interpret.call_count, generate.call_count), (1, 1))
        return result, generate.call_args.args[2]

    def test_18_keeps_apple_when_catalog_has_corresponding_variants(self):
        result, references = self.generate("18", [interpreted("18", ["iPhone 18"], ["苹果"])], [{
            "id": "m0", "brand": "苹果", "model": "18", "normalized_text": "苹果 18（版本待定）",
            "fields": [{"name": "品牌名称", "value": "苹果"}],
        }])
        self.assertEqual((references[0]["model_queries"], references[0]["brand_hints"]), (["18"], []))
        candidates = {item["model"] for item in references[0]["candidates"] if item["brand"] == "苹果"}
        self.assertEqual(candidates, {"iPhone 18 Pro", "iPhone 18 Pro Max"})
        self.assertEqual(result["mentions"][0]["brand"], "苹果")
        self.assertEqual(result["mentions"][0]["model"], "18")
        self.assertEqual(result["normalized_text"], "苹果 18（版本待定）")

    def test_1111_clears_invented_identity_and_table_fields(self):
        for fields_only in (False, True):
            with self.subTest(fields_only=fields_only):
                proposal = {"id": "m0", "normalized_text": "苹果 iPhone 1111 256G",
                            "other_description": "已按苹果补全", "fields": [
                                {"name": "品牌名称", "value": "苹果"},
                                {"name": "型号名称", "value": "iPhone 1111"},
                                {"name": "容量", "value": "256G"},
                            ]}
                if not fields_only:
                    proposal.update(brand="苹果", model="iPhone 1111", category="手机")
                result, references = self.generate("1111", [interpreted("1111", ["iPhone 11"], ["苹果"])], [proposal])
                self.assertEqual(references[0]["model_queries"], ["1111"])
                self.assertEqual(references[0]["brand_hints"], [])
                self.assertEqual(references[0]["candidates"], [])
                item = result["mentions"][0]
                self.assertEqual((item["brand"], item["model"], item["fields"], item["other_description"]), ("", "1111", [], ""))
                self.assertEqual(result["normalized_text"], "1111")
                self.assertNotIn("苹果", result["reason"])
                row = _mention_fields(item, 0, "私聊", "offline-not-written")
                self.assertEqual((row["品牌"], row["型号"], row["容量"]), ("", "1111", ""))

    def test_numeric_queries_never_use_fuzzy_or_partial_numbers(self):
        index = ProductKnowledgeIndex(self.products)
        for number in ("1111", "118", "1818", "１１１１"):
            with self.subTest(number=number):
                reference = index.retrieve([{"id": "m0", **interpreted(number, ["iPhone 11"], ["苹果"])}])[0]
                self.assertEqual(reference["candidates"], [])
        reference = index.retrieve([{"id": "m0", **interpreted("11", ["11"])}])[0]
        self.assertEqual([candidate["model"] for candidate in reference["candidates"]], ["iPhone 11"])

    def test_empty_interpretation_keeps_unknown_number_without_brand(self):
        result, references = self.generate("1111", [], [{"id": "m0", "brand": "苹果", "model": "iPhone 11",
                                                       "normalized_text": "苹果 iPhone 11"}])
        self.assertEqual(references[0]["candidates"], [])
        self.assertEqual(result["mentions"][0]["model"], "1111")
        self.assertEqual(result["normalized_text"], "1111")

    def test_non_apple_catalog_match_does_not_support_apple_default(self):
        self.products += (product("other1111", "Phone 1111", "其他品牌"),)
        result, references = self.generate("1111", [interpreted("1111", ["1111"])], [{
            "id": "m0", "brand": "苹果", "model": "iPhone 1111", "normalized_text": "苹果 iPhone 1111",
        }])
        self.assertEqual({item["brand"] for item in references[0]["candidates"]}, {"其他品牌"})
        self.assertEqual((result["mentions"][0]["brand"], result["normalized_text"]), ("", "1111"))
        result, _ = self.generate("1111", [interpreted("1111", ["1111"])], [{
            "id": "m0", "brand": "其他品牌", "model": "Phone 1111", "normalized_text": "其他品牌 Phone 1111",
        }])
        self.assertEqual(result["mentions"][0]["brand"], "其他品牌")

    def test_bad_generated_source_does_not_reintroduce_apple(self):
        result, _ = self.generate("１１１１", [interpreted("苹果1111", ["11"], ["苹果"])], [{
            "id": "unmatched", "source": "苹果1111", "normalized_text": "苹果1111", "brand": "苹果",
        }])
        self.assertEqual(result["normalized_text"], "１１１１")
        self.assertEqual((result["mentions"][0]["brand"], result["mentions"][0]["model"]), ("", "1111"))

    def test_explicit_brand_and_non_numeric_model_are_unchanged(self):
        for source, brand, model in (("苹果1111", "苹果", "1111"), ("曜隼QXZ999", "曜隼", "QXZ999"),
                                     ("我要苹果1111", "苹果", "1111"), ("我要小米1111", "小米", "1111")):
            with self.subTest(source=source):
                fragment = "1111" if source.startswith("我要") else source
                result, _ = self.generate(source, [interpreted(fragment, [model], [brand])], [{
                    "id": "m0", "brand": brand, "model": model, "normalized_text": source,
                }])
                self.assertEqual((result["mentions"][0]["brand"], result["mentions"][0]["model"]), (brand, model))

    def test_unknown_number_does_not_change_another_products_result(self):
        sources = [interpreted("18", ["18"]), interpreted("1111", ["iPhone 11"], ["苹果"])]
        result, references = self.generate("18；1111", sources, [
            {"id": "m0", "brand": "苹果", "model": "18", "normalized_text": "苹果18（版本待定）"},
            {"id": "m1", "brand": "苹果", "model": "iPhone 1111", "normalized_text": "苹果1111"},
        ])
        self.assertEqual(references[1]["candidates"], [])
        self.assertEqual([item["brand"] for item in result["mentions"]], ["苹果", ""])
        self.assertEqual(result["normalized_text"], "苹果18（版本待定）\n1111")

    def test_prompts_require_catalog_evidence_without_extra_model_calls(self):
        responses = [{"mentions": [interpreted("1111", ["iPhone 11"], ["苹果"])]}, {
            "normalized_text": "苹果1111", "mentions": [{"id": "m0", "brand": "苹果", "model": "iPhone1111",
                                                          "normalized_text": "苹果1111"}],
        }]
        transport = Mock(side_effect=[{"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(response, ensure_ascii=False)}}]} for response in responses])
        client = ChatCompletionClient("https://offline.invalid/v1/chat/completions", "mock", {}, transport=transport)
        result = self.service.generate("1111", directory="excel", interpret=client.interpret, generate=client.generate)
        self.assertEqual(result["normalized_text"], "1111")
        self.assertEqual(transport.call_count, 2)
        for call in transport.call_args_list:
            prompt = call.args[2]["messages"][0]["content"]
            self.assertIn("目录candidates", prompt)
            self.assertIn("1111", prompt)
            self.assertIn("品牌留空", prompt)

    def test_single_one_keeps_existing_confirmation_behavior(self):
        interpret, generate = Mock(), Mock()
        result = self.service.generate("1", directory="excel", interpret=interpret, generate=generate)
        self.assertFalse(result["has_products"])
        interpret.assert_not_called()
        generate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
