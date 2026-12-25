"""成色与商品身份分离的离线回归，只使用合成目录和模型 mock。"""
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from unittest import mock

# Support the prescribed isolated (-I -B) interpreter invocation.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server.sku.message import build_product_completion_batch
from server.sku.normalizer import ChatCompletionClient, Product, ProductNormalizer


def product(key, model, brand="苹果"):
    return Product(
        key=key, brand_id="brand-" + brand, brand=brand, model_id="model-" + key,
        model=model, category="手机", series="合成系列",
        names={"品牌名称": brand, "型号名称": model, "一级类目名称": "手机"},
        attributes={"容量": {"128G", "256G"}, "颜色": {"黑色"}},
        sources=[{"file": "synthetic.xlsx", "sheet": "合成目录", "row": 2}],
    )


def interpreted(source, queries=(), **values):
    return {"source": source, "model_queries": list(queries), "brand_hints": [],
            "attributes": [], "constraints": [], **values}


class SkuConditionTests(unittest.TestCase):
    def setUp(self):
        self.products = (product("18pm", "iPhone 18 Pro Max"), product("ipad", "iPad 10", "苹果"))
        self.report = {"ready": True, "version": "synthetic", "error": "", "schema": {
            "name_fields": ["品牌名称", "型号名称", "一级类目名称"],
            "attribute_fields": ["容量", "颜色"], "id_fields": [],
        }}
        self.catalog = mock.Mock()
        self.catalog.refresh.side_effect = lambda _: (self.products, deepcopy(self.report))
        self.service = ProductNormalizer(self.catalog)
        blocker = mock.patch("urllib.request.urlopen", side_effect=AssertionError("离线测试禁止网络调用"))
        self.network = blocker.start()
        self.addCleanup(blocker.stop)
        self.addCleanup(self.network.assert_not_called)

    def run_generate(self, text, interpretation, proposals, normalized=None):
        interpret = mock.Mock(return_value=deepcopy(interpretation))
        generate = mock.Mock(return_value={
            "normalized_text": normalized or "\n".join(item.get("normalized_text", text) for item in proposals),
            "mentions": deepcopy(proposals),
        })
        result = self.service.normalize(text, interpret=interpret, generate=generate)
        self.assertNotEqual(result["status"], "unavailable", result)
        self.assertEqual(result["original_text"], text)
        self.assertTrue(result["has_products"])
        interpret.assert_called_once()
        generate.assert_called_once()
        return result, generate.call_args.args[2]

    def test_batch_condition_identity_without_recognized_attributes_is_cleared(self):
        text = "我要一斤小花靓"
        for key, field_name in (("model", "型号名称"), ("brand", "品牌名称")):
            for fields_only in (False, True):
                with self.subTest(key=key, fields_only=fields_only):
                    proposal = {"id": "m0", "source": text, "normalized_text": "品牌/型号：小花靓 一台",
                                "other_description": "一斤（500g）", "fields": []}
                    if fields_only:
                        proposal["fields"] = [{"name": field_name, "value": "小花靓"},
                                              {"name": "其他描述", "value": "一斤（500g）"}]
                    else:
                        proposal[key] = "小花靓"
                    result, references = self.run_generate(text, {"mentions": [interpreted(
                        text, ["小花靓"], constraints=["一斤"])]}, [proposal])
                    item = result["mentions"][0]
                    self.assertEqual(references[0]["attributes"], [])
                    self.assertEqual(item["brand"], "")
                    self.assertEqual(item["model"], "")
                    self.assertEqual(item["other_description"], text)
                    self.assertEqual(item["normalized_text"], text)
                    self.assertEqual(result["normalized_text"], text)
                    self.assertNotIn(field_name, [field["name"] for field in item["fields"]])
                    self.assertNotIn("500", str(item))
                    self.assertNotIn("一台", str(item))

    def test_condition_only_interpretation_omission_keeps_a_mention(self):
        for text in ("想要一些小花靓", "我要一斤小花靓", "小花", "大花", "靓机", "充新", "9成新", "95新以上", "不要小花靓"):
            with self.subTest(text=text):
                result, references = self.run_generate(text, {"mentions": []}, [{
                    "id": "m0", "source": text, "normalized_text": text,
                    "brand": "", "model": "", "other_description": text, "fields": [],
                }])
                self.assertNotIn("skip_reason", result)
                self.assertEqual(len(result["mentions"]), 1)
                self.assertEqual(references[0]["model_queries"], [])
                self.assertEqual(references[0]["candidates"], [])
                self.assertEqual(result["mentions"][0]["other_description"], text)

    def test_empty_model_queries_never_recall_from_condition_or_quantity_source(self):
        self.products += (product("noise", "小花靓 Max"), product("number-noise", "Phone 95"))
        for text in ("一斤小花靓", "95新以上"):
            with self.subTest(text=text):
                result, references = self.run_generate(text, {"mentions": [interpreted(
                    text, attributes=[{"name": "成色", "value": text, "source_text": text}])]}, [{
                        "id": "m0", "normalized_text": text, "other_description": text, "fields": [],
                    }])
                self.assertEqual(result["candidate_count"], 0)
                self.assertEqual(references[0]["model_queries"], [])
                self.assertEqual(references[0]["candidates"], [])
                self.assertEqual((result["mentions"][0]["brand"], result["mentions"][0]["model"]), ("", ""))

    def test_brand_only_queries_recall_the_brand_without_using_source_attributes(self):
        self.products += (product("unrelated", "苹果", "合成乙牌"), product("condition-noise", "小花靓 Max", "合成乙牌"))
        text = "苹果，小花靓"
        result, references = self.run_generate(text, {"mentions": [interpreted(
            text, brand_hints=["苹果"], attributes=[{"name": "成色", "value": "小花靓"}])]}, [{
                "id": "m0", "brand": "苹果", "normalized_text": text, "other_description": "小花靓", "fields": [],
            }])
        self.assertEqual({item["candidate_id"] for item in references[0]["candidates"]}, {"18pm", "ipad"})
        self.assertEqual((result["mentions"][0]["brand"], result["mentions"][0]["model"]), ("苹果", ""))

    def test_irrelevant_candidate_cannot_refill_a_cleared_identity(self):
        self.products = (product("noise", "小花靓 Max"),)
        text = "我要一斤小花靓"
        result, references = self.run_generate(text, {"mentions": [interpreted(text, ["小花靓"])]}, [{
            "id": "m0", "model": "小花靓", "normalized_text": "苹果小花靓 一台", "fields": [],
        }])
        self.assertTrue(references[0]["candidates"])
        self.assertEqual((result["mentions"][0]["brand"], result["mentions"][0]["model"]), ("", ""))
        self.assertEqual(result["normalized_text"], text)

    def test_known_model_and_brand_with_condition_keep_their_identity(self):
        text = "我想要一台18pm，小花靓"
        result, references = self.run_generate(text, {"mentions": [interpreted(
            text, ["iPhone 18 Pro Max"], brand_hints=["苹果"],
            attributes=[{"name": "成色", "value": "小花靓", "source_text": "小花靓", "polarity": "equal"}],
        )]}, [{"id": "m0", "brand": "苹果", "model": "iPhone 18 Pro Max",
               "normalized_text": "苹果 iPhone 18 Pro Max 一台，小花靓", "other_description": "一台，小花靓",
               "fields": [{"name": "品牌名称", "value": "苹果"}, {"name": "型号名称", "value": "iPhone 18 Pro Max"}]}])
        item = result["mentions"][0]
        self.assertEqual((item["brand"], item["model"]), ("苹果", "iPhone 18 Pro Max"))
        self.assertEqual(item["other_description"], "一台，小花靓")
        self.assertEqual(references[0]["candidates"][0]["candidate_id"], "18pm")
        self.assertEqual(result["normalized_text"], item["normalized_text"])

    def test_explicit_oov_identities_and_condition_substrings_are_preserved(self):
        for brand, model in (("曜隼制造", "QXZ999"), ("小花靓工坊", "小花靓特制X9")):
            with self.subTest(brand=brand, model=model):
                text = brand + model
                fields = [{"name": "品牌名称", "value": brand}, {"name": "型号名称", "value": model}]
                result, references = self.run_generate(text, {"mentions": [interpreted(
                    text, [model], brand_hints=[brand])]}, [{
                        "id": "m0", "brand": brand, "model": model, "normalized_text": text, "fields": fields,
                    }])
                self.assertEqual(references[0]["candidates"], [])
                item = result["mentions"][0]
                self.assertEqual((item["brand"], item["model"]), (brand, model))
                self.assertEqual([(value["name"], value["value"]) for value in item["fields"]],
                                 [(value["name"], value["value"]) for value in fields])
                self.assertEqual(item["other_description"], "")

    def test_negation_and_range_survive_identity_repair(self):
        for text, wrong_identity in (("不要小花靓", "小花靓"), ("95新以上", "95新"), ("不要9成新", "9成新")):
            with self.subTest(text=text):
                result, _ = self.run_generate(text, {"mentions": [interpreted(text, [wrong_identity])]}, [{
                    "id": "m0", "model": wrong_identity, "normalized_text": "型号" + wrong_identity,
                    "other_description": wrong_identity,
                    "fields": [{"name": "型号名称", "value": wrong_identity},
                               {"name": "其他描述", "value": wrong_identity}],
                }])
                item = result["mentions"][0]
                self.assertEqual(item["model"], "")
                self.assertEqual(item["other_description"], text)
                self.assertEqual(item["fields"][0]["value"], text)
                self.assertEqual(result["normalized_text"], text)

    def test_short_source_keeps_original_quantity_negation_and_range(self):
        for text, source in (("我要一斤小花靓", "小花靓"), ("不要小花靓", "小花靓"), ("95新以上", "95新")):
            with self.subTest(text=text):
                result, _ = self.run_generate(text, {"mentions": [interpreted(source, [source])]}, [{
                    "id": "m0", "source": source, "model": source,
                    "normalized_text": "型号：" + source, "other_description": source, "fields": [],
                }])
                item = result["mentions"][0]
                self.assertEqual(item["text"], source)
                self.assertEqual(item["model"], "")
                self.assertEqual(item["other_description"], text)
                self.assertEqual(item["normalized_text"], text)
                self.assertEqual(result["normalized_text"], text)

    def test_literal_catalog_identity_takes_precedence_over_condition_word(self):
        for key in ("brand", "model"):
            with self.subTest(key=key):
                brand, model = ("小花靓", "Q1") if key == "brand" else ("目录牌", "小花靓")
                self.products = (product("literal", model, brand),)
                text = brand + " " + model
                queries = [] if key == "brand" else [model]
                result, references = self.run_generate(text, {"mentions": [interpreted(
                    text, queries, brand_hints=[brand])]}, [{
                        "id": "m0", "brand": brand, "model": model, "normalized_text": text,
                        "fields": [{"name": "品牌名称", "value": brand}, {"name": "型号名称", "value": model}],
                    }])
                self.assertEqual(references[0]["candidates"][0]["candidate_id"], "literal")
                self.assertEqual((result["mentions"][0]["brand"], result["mentions"][0]["model"]), (brand, model))
                self.assertEqual(len(result["mentions"][0]["fields"]), 2)
                self.assertEqual(result["mentions"][0]["other_description"], "")

    def test_capacity_choices_and_condition_requirements_still_reach_snapshot(self):
        text = "18pm 256 128无拆修，成色小花靓以上"
        other = "无拆修，成色小花靓以上"
        result, _ = self.run_generate(text, {"mentions": [interpreted(text, ["iPhone 18 Pro Max"], attributes=[
            {"name": "容量", "value": "256", "polarity": "equal"},
            {"name": "容量", "value": "128", "polarity": "equal"},
        ])]}, [{"id": "m0", "brand": "苹果", "model": "iPhone 18 Pro Max",
               "normalized_text": "苹果 iPhone 18 Pro Max 256G或128G " + other, "other_description": other,
               "fields": [{"name": "容量", "value": size, "polarity": "equal"} for size in ("256G", "128G", "256G")]}])
        snapshot = build_product_completion_batch(result, ["synthetic-message"])
        self.assertEqual([value["value"] for value in snapshot["mentions"][0]["fields"]], ["256G", "128G"])
        self.assertEqual(snapshot["mentions"][0]["other_description"], other)
        self.assertEqual(snapshot["mentions"][0]["text"], text)

    def test_multiple_products_keep_independent_fields_and_display(self):
        sources = ["18pm 256小花靓", "iPad10 128充新"]
        descriptions = ["苹果 iPhone 18 Pro Max 256G 小花靓", "苹果 iPad 10 128G 充新"]
        models = ["iPhone 18 Pro Max", "iPad 10"]
        result, references = self.run_generate("；".join(sources), {"mentions": [
            interpreted(source, [model]) for source, model in zip(sources, models)
        ]}, [{"id": f"m{index}", "brand": "苹果", "model": models[index],
             "normalized_text": descriptions[index], "other_description": condition,
             "fields": [{"name": "容量", "value": capacity}]} for index, condition, capacity in (
                 (0, "小花靓", "256G"), (1, "充新", "128G"))])
        self.assertEqual(len(references), 2)
        self.assertEqual([item["text"] for item in result["mentions"]], sources)
        self.assertEqual([item["normalized_text"] for item in result["mentions"]], descriptions)
        self.assertEqual([item["fields"][0]["value"] for item in result["mentions"]], ["256G", "128G"])
        self.assertEqual(result["normalized_text"], "\n".join(descriptions))

    def test_two_stage_prompts_and_injected_transport_cover_condition_only_request(self):
        text = "我要一斤小花靓"
        responses = [{"mentions": [interpreted(text, constraints=["一斤"], attributes=[
            {"name": "成色", "value": "小花靓", "source_text": "小花靓", "polarity": "equal"},
        ])]}, {"normalized_text": "一斤，小花靓", "mentions": [
            {"id": "m0", "brand": "", "model": "", "normalized_text": "一斤，小花靓",
             "other_description": "一斤，小花靓", "fields": []},
        ]}]
        transport = mock.Mock(side_effect=[{"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps(response, ensure_ascii=False)}}]} for response in responses])
        client = ChatCompletionClient("https://offline.invalid/v1/chat/completions", "mock", {}, transport=transport)
        result = self.service.normalize(text, interpret=client.interpret, generate=client.generate)
        self.assertEqual(result["mentions"][0]["other_description"], "一斤，小花靓")
        self.assertEqual(result["candidate_count"], 0)
        self.assertEqual(transport.call_count, 2)
        for call in transport.call_args_list:
            prompt = call.args[2]["messages"][0]["content"]
            self.assertIn("成色", prompt)
            self.assertIn("一斤", prompt)
            self.assertIn("brand", prompt)


if __name__ == "__main__":
    unittest.main()
