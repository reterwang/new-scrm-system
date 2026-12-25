"""Model-first field completion with catalog-backed, per-field acceptance."""
from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
import re
import time
import unicodedata

from .message import MAX_FIELDS, normalize_other_description
from .knowledge import ProductKnowledgeIndex
from .normalizer import (
    MAX_INPUT_LENGTH, MAX_MENTIONS, CatalogCache, Product, compact,
    matching_products, recall_products, _candidate_evidence, _numbers,
    _proposal_mentions, _query_is_faithful, _original_spans, emit_product_event,
    _condition_identity, _condition_only, _numeric_model_token,
)


MAX_SHOWN_CANDIDATES = 12
IDENTITY_FIELDS = ("品牌名称", "型号名称", "系列名称")


def _key(value: str) -> str:
    return re.sub(r"[\s_·\-‐‑–—]+", "", unicodedata.normalize("NFKC", value).casefold())


def _attribute_key(value: str) -> str:
    text = _key(value)
    return re.sub(r"(?<=\d)(?:gb|g)(?![a-z])", "g", re.sub(r"(?<=\d)(?:tb|t)(?![a-z])", "t", text))


def _canonical(product: Product, name: str, value: str) -> str | None:
    options = product.values(name)
    for option in options:
        if _key(value) == _key(option) or (name in product.attributes and _attribute_key(value) == _attribute_key(option)):
            return option
        if name == "型号名称":
            brand = _key(product.brand)
            left, right = _key(value), _key(option)
            if left.startswith(brand):
                left = left[len(brand):]
            if right.startswith(brand):
                right = right[len(brand):]
            if left and left == right:
                return option
    return None


def _fields(value: object, *, keep_capacity_choices: bool = False) -> list[dict]:
    if isinstance(value, dict):
        value = [{"name": name, "value": content} if not isinstance(content, dict)
                 else {**content, "name": name} for name, content in value.items()]
    if not isinstance(value, list):
        return []
    output = []
    seen = set()
    for item in value[:MAX_FIELDS]:
        if not isinstance(item, dict):
            continue
        name, content = item.get("name"), item.get("value")
        if not isinstance(name, str) or not isinstance(content, str) or not name.strip() or len(content) > 256:
            continue
        name = name.strip()
        key = (name, content.strip(), str(item.get("polarity") or "equal")) if keep_capacity_choices and name == "容量" else name
        if key in seen:
            continue
        seen.add(key)
        output.append({"name": name, "value": content.strip(), "basis": str(item.get("basis") or "unspecified")[:40],
                       "source_text": item.get("source_text") if isinstance(item.get("source_text"), str) else "",
                       "reason": str(item.get("reason") or "")[:300],
                       "polarity": str(item.get("polarity") or "equal")[:20]})
    return output


def _safe_model_source(item: dict, proposal: dict, fields: list[dict]) -> str:
    source = proposal.get("model_source")
    if isinstance(source, str) and source:
        spans = _original_spans(item["text"], source)
        if len(spans) == 1:
            return item["text"][spans[0][0]:spans[0][1]]
    for field in fields:
        if field["name"] == "型号名称" and field["source_text"]:
            spans = _original_spans(item["text"], field["source_text"])
            if len(spans) == 1:
                return item["text"][spans[0][0]:spans[0][1]]
    return item["text"]


def _proof(products: list[Product], name: str, value: str) -> list[dict]:
    evidence = []
    for product in products:
        canonical = _canonical(product, name, value)
        if canonical is None:
            continue
        for location in product.proof(name, canonical):
            if location not in evidence and len(evidence) < 4:
                evidence.append(location)
    return evidence


def _find_source(item: dict, field: dict, value: str) -> tuple[int, int] | None:
    source = field.get("source_text") or ""
    spans = _original_spans(item["text"], source) if source else []
    if len(spans) == 1:
        return item["start"] + spans[0][0], item["start"] + spans[0][1]
    # Infer an anchor only when the actual directory value occurs in the
    # original text. Spelling corrections require an explicit source anchor.
    spans = _original_spans(item["text"], value) if value else []
    if len(spans) == 1:
        return item["start"] + spans[0][0], item["start"] + spans[0][1]
    return None


def _negative_or_range(text: str, span: tuple[int, int]) -> str:
    start, end = span
    before, after = text[max(0, start - 8):start], text[end:end + 6]
    inside = text[start:end]
    if re.search(r"(?:不要|排除|不选|不是|别要|不接受|不含|非)\s*$", before) or re.search(r"不要|排除|不选|不是|不接受|不含|非", inside):
        return "exclude"
    if (re.search(r"(?:至少|最多|不低于|不高于|大于|小于|超过)\s*$", before)
            or re.search(r"至少|最多|不低于|不高于|大于|小于|以上|以下|以内|起步|左右|不限|任选", inside)
            or re.match(r"\s*(?:以上|以下|以内|起步|左右|到|至|[~～\-])", after)):
        return "range"
    return "equal"


def _numeric_compatible(source: str, value: str) -> bool:
    raw_numbers = set(_numbers(source))
    value_numbers = set(_numbers(value))
    if not raw_numbers.issubset(value_numbers):
        return False
    # Explicit suffixes cannot disappear in a semantic correction.
    return _query_is_faithful(source, value) if _numbers(source) == _numbers(value) else all(
        suffix in unicodedata.normalize("NFKC", value).casefold()
        for suffix in re.findall(r"pro|max|mini|ultra|plus|\bse\b|\+", unicodedata.normalize("NFKC", source).casefold()))


def _semantic_anchor(source: str, product: Product) -> bool:
    """A numeric or lexical anchor must link an unrecognized name to a draft."""
    if _numbers(source):
        return _numeric_compatible(source, product.model)
    left, right = compact(source), compact(product.core())
    if left and (left in right or right in left):
        return True
    from difflib import SequenceMatcher
    return bool(min(len(left), len(right)) >= 2 and SequenceMatcher(None, left, right).ratio() >= 0.55)


def _candidate(product: Product, routes: list[str], requested_fields: set[str] | None = None) -> dict:
    requested_fields = requested_fields or set()
    return {"candidate_id": product.key, "brand": product.brand, "model": product.model,
            "category": product.category, "series": product.series, "fields": dict(product.names),
            "attributes": {name: sorted(values)[:10] for name, values in product.attributes.items() if name in requested_fields},
            "routes": routes, "source": list(product.sources[:1])}


def _interpreted_mentions(response: object) -> list[dict]:
    """Keep independent search hints and attribute conditions for each product."""
    from .normalizer import ModelRequestError
    rows = response.get("mentions") if isinstance(response, dict) else None
    if not isinstance(rows, list) or len(rows) > MAX_MENTIONS:
        raise ModelRequestError("描述理解未返回有效的商品列表，请重新生成")
    mentions = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not isinstance(row.get("source"), str):
            raise ModelRequestError("描述理解的商品格式无效，请重新生成")
        item = {"id": f"m{index}", "source": row["source"][:MAX_INPUT_LENGTH]}
        for name, limit in (("model_queries", 4), ("brand_hints", 4), ("variant_constraints", 8), ("constraints", 12)):
            values = row.get(name, [])
            item[name] = [value[:300] for value in values[:limit] if isinstance(value, str) and value.strip()] if isinstance(values, list) else []
        numeric = _numeric_model_token(item["source"])
        if numeric:
            item["model_queries"] = [numeric]
        attributes = row.get("attributes", [])
        item["attributes"] = [{name: str(value.get(name) or "")[:300]
                               for name in ("name", "value", "source_text", "polarity")}
                              for value in attributes[:MAX_FIELDS] if isinstance(value, dict)] if isinstance(attributes, list) else []
        mentions.append(item)
    return mentions


def _condition_identity_conflict(value: str, key: str, candidates: list[dict]) -> bool:
    return (_condition_identity(value)
            and not any(_key(candidate.get(key, "")) == _key(value) for candidate in candidates))


def _lookup_draft(products: tuple[Product, ...], fields: list[dict]) -> list[Product]:
    """Use proposed identities for recall, not as proof of the user's intent."""
    selectors = [field for field in fields if field["name"] in IDENTITY_FIELDS and field["value"]]
    if not selectors:
        return []
    matches = []
    for product in products:
        if all(_canonical(product, field["name"], field["value"]) is not None for field in selectors):
            matches.append(product)
    return matches


def _identity_pool(products: tuple[Product, ...], fields: list[dict]) -> list[Product]:
    """A proposed brand must not remove other brands sharing the same model."""
    model = next((field for field in fields if field["name"] == "型号名称" and field["value"]), None)
    series = next((field for field in fields if field["name"] == "系列名称" and field["value"]), None)
    selector = model or series
    if selector is None:
        return []
    return [product for product in products if _canonical(product, selector["name"], selector["value"]) is not None]


def _review_map(response: object) -> dict[str, list[dict]]:
    rows = response.get("mentions", []) if isinstance(response, dict) else []
    if not isinstance(rows, list):
        return {}
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or row["id"] in result:
            continue
        fields = row.get("fields")
        if not isinstance(fields, list):
            continue
        result[row["id"]] = [dict(field) for field in fields[:MAX_FIELDS] if isinstance(field, dict)]
    return result


def _make_draft_text(text: str, items: list[dict], drafts: dict[str, list[dict]], model_sources: dict[str, str]) -> str:
    patches = []
    for item in items:
        if item["status"] != "pending":
            continue
        fields = drafts[item["id"]]
        model_source = model_sources[item["id"]]
        model_span = _find_source(item, {"source_text": model_source}, "")
        model_field = next((field for field in fields if field["name"] == "型号名称" and field["value"]), None)
        brand_field = next((field for field in fields if field["name"] == "品牌名称" and field["value"]), None)
        if model_field and model_span:
            replacement = model_field["value"]
            if brand_field and not compact(replacement).startswith(compact(brand_field["value"])):
                replacement = brand_field["value"] + replacement
            patches.append((*model_span, replacement))
        elif brand_field and not compact(item["text"]).startswith(compact(brand_field["value"])):
            patches.append((item["start"], item["start"], brand_field["value"]))
        for field in fields:
            if field["name"] in IDENTITY_FIELDS or not field["value"]:
                continue
            span = _find_source(item, field, field["value"])
            if span and not any(span[0] < end and span[1] > start for start, end, _ in patches):
                patches.append((*span, field["value"]))
    result = text
    for start, end, replacement in sorted(patches, reverse=True):
        result = result[:start] + replacement + result[end:]
    return result


class FieldCompletionService:
    def __init__(self, catalog: CatalogCache, *, logger=None):
        self.catalog = catalog
        self.logger = logger

    def generate(self, text: str, *, directory: str, generate: Callable, interpret: Callable | None = None) -> dict:
        """Retrieve per-model knowledge, then directly return the generated text."""
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_INPUT_LENGTH:
            raise ValueError(f"问题必须为 1 至 {MAX_INPUT_LENGTH} 个字符")
        if unicodedata.normalize("NFKC", text).strip() == "1":
            return {"original_text": text, "draft_text": text, "normalized_text": text, "changed": False,
                    "status": "unchanged", "reason": "单独的1是确认信号，已跳过产品补全",
                    "matches": [], "mentions": [], "has_products": False, "skip_reason": "no_product",
                    "candidate_count": 0, "catalog_version": ""}
        products, report = self.catalog.refresh(directory)
        schema = report.get("schema") or {"name_fields": ["品牌名称", "型号名称"], "attribute_fields": [], "id_fields": []}
        knowledge = ProductKnowledgeIndex(products)
        result = {"original_text": text, "draft_text": "", "normalized_text": "", "changed": False,
                  "status": "unavailable", "reason": "", "matches": [], "mentions": [], "has_products": None,
                  "candidate_count": 0, "catalog_version": report.get("version", ""),
                  "reference_status": "ready" if report["ready"] else "unavailable",
                  "reference_error": report.get("error", "")}
        failure_stage = "interpretation" if interpret is not None else "retrieval"
        stage_started = time.perf_counter()
        try:
            if interpret is not None:
                emit_product_event(self.logger, "product_identification_started", input_chars=len(text),
                                   input_line_count=max(1, len(text.splitlines())))
                interpretation = interpret(text, schema, knowledge.brands)
                items = _interpreted_mentions(interpretation)
                numeric = _numeric_model_token(text)
                if numeric:
                    items = [{"id": "m0", "source": text, "model_queries": [numeric], "brand_hints": [],
                              "attributes": [], "variant_constraints": [], "constraints": []}]
                for item in items:
                    if _numeric_model_token(item["source"]):
                        item["brand_hints"] = [hint for hint in item["brand_hints"]
                                               if _key(hint) not in {"苹果", "apple"}
                                               or re.search(r"苹果|iphone|\bapple\b", text, re.I)]
                if not items and _condition_only(text):
                    items = [{"id": "m0", "source": text, "model_queries": [], "brand_hints": [],
                              "attributes": [], "variant_constraints": [], "constraints": [text]}]
                emit_product_event(self.logger, "product_identification_completed",
                                   elapsed_ms=round((time.perf_counter() - stage_started) * 1000),
                                   has_products=bool(items), mention_count=len(items),
                                   mentions=[{"id": item["id"], "source_chars": len(item["source"]),
                                              "query_count": len(item["model_queries"]),
                                              "attribute_count": len(item["attributes"])} for item in items])
                if not items:
                    return {**result, "status": "unchanged", "has_products": False, "skip_reason": "no_product",
                            "normalized_text": text, "draft_text": text, "reason": "未涉及产品描述，已跳过产品补全"}
            else:
                items = [{"id": "m0", "source": text, "model_queries": [text], "brand_hints": [],
                          "attributes": [], "variant_constraints": [], "constraints": []}]
            result["has_products"] = bool(items)
            result["mentions"] = [{"id": item["id"], "text": item["source"], "status": "unavailable",
                                   "normalized_text": "", "fields": []} for item in items]
            failure_stage = "retrieval"
            stage_started = time.perf_counter()
            references = knowledge.retrieve(items)
            emit_product_event(self.logger, "product_knowledge_completed",
                               elapsed_ms=round((time.perf_counter() - stage_started) * 1000),
                               reference_status=result["reference_status"],
                               mention_count=len(references), candidate_count=sum(len(item.get("candidates", [])) for item in references),
                               unmatched_count=sum(not item.get("candidates") for item in references),
                               truncated_count=sum(bool(item.get("truncated")) for item in references))
            generation_schema = {**schema, "interpreted": interpret is not None}
            if interpret is not None:
                constraints = interpretation.get("constraints", [])
                generation_schema["constraints"] = [value[:300] for value in constraints[:12] if isinstance(value, str)] if isinstance(constraints, list) else []
            result["candidate_count"] = sum(len(item.get("candidates", [])) for item in references)
            failure_stage = "generation"
            stage_started = time.perf_counter()
            emit_product_event(self.logger, "product_generation_started", mention_count=len(items),
                               candidate_count=result["candidate_count"])
            response = generate(text, generation_schema, references)
            normalized = response.get("normalized_text") if isinstance(response, dict) else None
            if not isinstance(normalized, str) or not normalized.strip():
                emit_product_event(self.logger, "product_stage_failed", stage=failure_stage,
                                   elapsed_ms=round((time.perf_counter() - stage_started) * 1000),
                                   error_kind="missing_normalized_text", mention_count=len(items), has_products=True)
                return {**result, "failure_stage": failure_stage, "reason": "模型未返回补全后的完整文本，请重新生成"}
            mentions = []
            repaired_identity = False
            repaired_numeric = False
            raw_mentions = response.get("mentions", [])
            if isinstance(raw_mentions, list):
                for index, proposal in enumerate(raw_mentions[:MAX_MENTIONS]):
                    if not isinstance(proposal, dict):
                        continue
                    source = proposal.get("source", proposal.get("text", ""))
                    if not isinstance(source, str):
                        source = ""
                    brand = proposal.get("brand", "")
                    item_id = proposal.get("id")
                    context = next((item for item in references if item["id"] == item_id), None)
                    if context is None:
                        context = next((item for item in references if item.get("source") == source), None)
                    candidates = context.get("candidates", []) if context else []
                    selected = proposal.get("candidate_ids", [])
                    selected = selected if isinstance(selected, list) else []
                    sources = [location for candidate in candidates if candidate["candidate_id"] in selected
                               for location in candidate.get("source", [])]
                    product_text = proposal.get("normalized_text")
                    product_text = product_text.strip() if isinstance(product_text, str) else ""
                    fields = _fields(proposal.get("fields"), keep_capacity_choices=True)
                    for field in fields:
                        if field["name"] == "其他描述":
                            field["value"] = normalize_other_description(field["value"])
                    identity_pool = [candidate for candidate in candidates if candidate["candidate_id"] in selected] or candidates
                    brand = brand.strip() if isinstance(brand, str) else ""
                    model = proposal.get("model")
                    model = model.strip() if isinstance(model, str) else ""
                    category = proposal.get("category")
                    category = category.strip() if isinstance(category, str) else ""
                    identities = {"brand": brand, "model": model, "category": category}
                    condition_conflict = False
                    for key, field_name in (("brand", "品牌名称"), ("model", "型号名称")):
                        if _condition_identity_conflict(identities[key], key, candidates):
                            identities[key] = ""
                            condition_conflict = True
                        invalid = [field for field in fields if field["name"] == field_name
                                   and _condition_identity_conflict(field["value"], key, candidates)]
                        if invalid:
                            fields = [field for field in fields if field not in invalid]
                            condition_conflict = True
                    for key, field_name in (("brand", "品牌名称"), ("model", "型号名称"), ("category", "一级类目名称")):
                        if not identities[key]:
                            value = next((field["value"] for field in fields if field["name"] == field_name), "")
                            values = {candidate.get(key) for candidate in identity_pool if candidate.get(key)}
                            identities[key] = value or (next(iter(values)) if len(values) == 1 and not condition_conflict else "")
                    source = context["source"] if context else source
                    numeric = _numeric_model_token(source)
                    if not numeric and _numeric_model_token(text):
                        source, numeric = text, _numeric_model_token(text)
                    apple_supported = any(_key(candidate.get("brand", "")) in {"苹果", "apple"}
                                          and numeric in _numbers(candidate.get("model", ""))
                                          for candidate in candidates) if numeric else False
                    apple_proposed = (_key(identities["brand"]) in {"苹果", "apple"}
                                      or bool(re.search(r"苹果|iphone|\bapple\b", identities["model"] + " " + product_text, re.I)))
                    aliases = ("苹果", "apple", "iphone") if _key(identities["brand"]) in {"苹果", "apple"} else (identities["brand"],)
                    explicit_brand = bool(numeric and identities["brand"] and any(re.search(
                        re.escape(alias) + r"\s*" + re.escape(numeric) + r"(?![0-9])",
                        unicodedata.normalize("NFKC", text), re.I) for alias in aliases))
                    numeric_conflict = bool(numeric and not explicit_brand
                                            and (not candidates or (apple_proposed and not apple_supported)))
                    if numeric_conflict:
                        identities.update(brand="", model=numeric, category="")
                        fields, sources = [], []
                    brand, model, category = (identities[key] for key in ("brand", "model", "category"))
                    category = "平板" if category in {"平板", "平板电脑"} else "手机" if category == "手机" else ""
                    other = normalize_other_description(proposal.get("other_description"))
                    mention_reason = str(proposal.get("reason") or "模型根据商品知识生成")[:500]
                    if numeric_conflict:
                        repaired_identity = repaired_numeric = True
                        product_text, other = source or text, ""
                        mention_reason = "纯数字缺少相应目录证据，不补默认品牌，保留原数字。"
                    if condition_conflict and not numeric_conflict:
                        repaired_identity = True
                        # Preserve original units and qualifiers instead of rebuilding a positive condition.
                        product_text = other = text if _condition_only(text) else source
                        for constraint in context.get("constraints", []) if context else []:
                            if constraint in text and constraint not in other:
                                other += "，" + constraint
                        for field in fields:
                            if field["name"] == "其他描述":
                                field["value"] = other
                    mentions.append({"id": context["id"] if context else f"m{index}", "text": source,
                                     "normalized_text": product_text, "brand": brand, "model": model, "category": category,
                                     "other_description": other[:500],
                                     "status": "generated",
                                     "reason": mention_reason,
                                     "fields": [{**item, "status": "generated", "source": []} for item in fields],
                                     "candidates": candidates, "source": sources})
            if repaired_identity:
                normalized = "\n".join(item["normalized_text"] or item["text"] for item in mentions)
            changed = normalized != text
            reason = response.get("reason")
            reason = str(reason)[:500] if isinstance(reason, str) and reason.strip() else (
                "已根据品牌、型号及其属性补全描述" if changed else "模型判断原表述无需修改")
            if repaired_numeric:
                reason = "纯数字品牌只使用对应目录证据，未匹配的数字按原文保留。"
            matches = [{"brand": candidate["brand"], "model": candidate["model"], "source": candidate.get("source", [])}
                       for item in references for candidate in item.get("candidates", [])]
            returned_ids = {item["id"] for item in mentions}
            emit_product_event(self.logger, "product_generation_completed",
                               elapsed_ms=round((time.perf_counter() - stage_started) * 1000),
                               status="completed" if changed else "unchanged", normalized_chars=len(normalized),
                               expected_mention_count=len(items), returned_mention_count=len(mentions),
                               missing_mention_count=sum(item["id"] not in returned_ids for item in items),
                               mentions=[{"id": f"m{index}", "source_chars": len(item["text"]),
                                          "normalized_chars": len(item["normalized_text"]),
                                          "field_count": len(item["fields"]), "has_brand": bool(item["brand"]),
                                          "has_model": bool(item["model"])} for index, item in enumerate(mentions)])
            return {**result, "normalized_text": normalized, "draft_text": normalized,
                    "changed": changed, "status": "completed" if changed else "unchanged",
                    "reason": reason, "mentions": mentions, "matches": matches, "references": references}
        except Exception as exc:
            from .normalizer import ModelRequestError
            error_kind = exc.error_kind if isinstance(exc, ModelRequestError) else "timeout" if isinstance(exc, TimeoutError) else "processing_error"
            emit_product_event(self.logger, "product_stage_failed", stage=failure_stage,
                               elapsed_ms=round((time.perf_counter() - stage_started) * 1000),
                               error_kind=error_kind, has_products=result["has_products"],
                               mention_count=len(result["mentions"]))
            reason = str(exc) if isinstance(exc, ModelRequestError) else "模型生成失败，请检查接口或重新生成"
            return {**result, "failure_stage": failure_stage, "reason": reason}

    def normalize(self, text: str, *, directory: str, draft: Callable, review: Callable | None = None) -> dict:
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_INPUT_LENGTH:
            raise ValueError(f"问题必须为 1 至 {MAX_INPUT_LENGTH} 个字符")
        products, report = self.catalog.refresh(directory)
        result = {"original_text": text, "draft_text": text, "normalized_text": text, "changed": False,
                  "status": "unchanged", "reason": "", "matches": [], "mentions": [], "draft_mentions": [],
                  "candidate_count": 0, "catalog_version": report["version"]}
        if not report["ready"]:
            return {**result, "status": "unavailable", "reason": report["error"]}
        schema = report.get("schema") or {}
        allowed = set(schema.get("name_fields", [])) | set(schema.get("attribute_fields", []))
        try:
            response = draft(text, schema)
        except Exception:
            return {**result, "status": "unavailable", "reason": "模型补全请求或响应失败，原文保留"}
        proposals = response.get("mentions") if isinstance(response, dict) else None
        if not isinstance(proposals, list) or len(proposals) > MAX_MENTIONS:
            return {**result, "status": "unavailable", "reason": "模型草案格式无效或片段过多，原文保留"}
        anchors = [{**proposal, "query": proposal.get("source", "")} if isinstance(proposal, dict) else proposal for proposal in proposals]
        items = _proposal_mentions(text, anchors)
        drafts, model_sources, pools, route_candidates, batches = {}, {}, {}, {}, []
        for item, proposal in zip(items, proposals):
            item.pop("legacy_key", None)
            fields = _fields(proposal.get("fields")) if isinstance(proposal, dict) else []
            drafts[item["id"]] = fields
            item["fields"] = []
            item["candidates"] = []
            if item["status"] != "pending":
                continue
            model_source = _safe_model_source(item, proposal, fields)
            model_sources[item["id"]] = model_source
            direct = matching_products(model_source, products)
            original_recall = recall_products(model_source, products)
            proposed_recall = _lookup_draft(products, fields)
            draft_names = " ".join(field["value"] for field in fields if field["name"] in IDENTITY_FIELDS)
            fuzzy_draft = recall_products(draft_names, products) if draft_names else []
            routes = {}
            for route, rows in (("original", direct + original_recall), ("draft", proposed_recall + fuzzy_draft)):
                for product in rows:
                    routes.setdefault(product.key, {"product": product, "routes": []})
                    if route not in routes[product.key]["routes"]:
                        routes[product.key]["routes"].append(route)
            # Interleave both routes before the display limit; field checking
            # uses full pools independently of these shown candidates.
            ordered = []
            left, right = direct + original_recall, proposed_recall + fuzzy_draft
            for index in range(max(len(left), len(right))):
                for rows in (left, right):
                    if index < len(rows) and rows[index].key not in ordered:
                        ordered.append(rows[index].key)
            requested_fields = {field["name"] for field in fields}
            shown = [_candidate(routes[key]["product"], routes[key]["routes"], requested_fields)
                     for key in ordered[:MAX_SHOWN_CANDIDATES]]
            route_candidates[item["id"]] = {candidate["candidate_id"] for candidate in shown}
            pool = direct or _identity_pool(products, fields)
            pools[item["id"]] = {"direct": direct, "products": pool, "model_source": model_source}
            item["candidates"] = shown
            item["recall"] = {"original_count": len({product.key for product in direct + original_recall}),
                              "draft_count": len({product.key for product in proposed_recall + fuzzy_draft}),
                              "complete_count": len(routes), "shown_count": len(shown), "truncated": len(routes) > len(shown)}
            result["candidate_count"] += len(shown)
            batches.append({"id": item["id"], "source": item["text"], "model_source": model_source,
                            "draft_fields": fields, "original_brands": sorted({product.brand for product in direct}),
                            "original_match_count": len(direct), "candidates": shown})
        result["draft_text"] = _make_draft_text(text, items, drafts, model_sources)
        result["draft_mentions"] = [{"id": item["id"], "text": item["text"], "fields": drafts[item["id"]]} for item in items]
        reviewed = {}
        result["review_status"] = "not_requested"
        result["review_error"] = ""
        if batches and review is not None:
            try:
                reviewed = _review_map(review(text, batches))
                result["review_status"] = "completed" if reviewed else "invalid_response"
            except Exception:
                result["review_status"] = "unavailable"
                result["review_error"] = "候选校正未完成，仅采用可由原文和目录独立确认的字段"
        _current, current_report = self.catalog.refresh(directory)
        if not current_report["ready"] or current_report["version"] != report["version"]:
            return {**result, "status": "unavailable", "reason": "模型处理期间目录发生变化，原文保留", "mentions": []}
        patches, successes = [], []
        for item in items:
            if item["status"] != "pending":
                continue
            state = pools[item["id"]]
            pool = state["products"]
            review_fields = reviewed.get(item["id"], [])
            combined = deepcopy(drafts[item["id"]])
            # Second-round corrections can replace a field value, but its
            # original source anchor is retained if the reviewer omits it.
            for checked in review_fields:
                name, value = checked.get("name"), checked.get("value")
                if not isinstance(name, str) or not isinstance(value, str):
                    continue
                previous = next((field for field in combined if field["name"] == name), None)
                if previous is None:
                    combined.append({"name": name, "value": value, "basis": checked.get("basis", "unspecified"),
                                     "source_text": checked.get("source_text", ""), "reason": ""})
                elif checked.get("decision") == "accept":
                    previous.update(value=value, basis=checked.get("basis", previous["basis"]),
                                    source_text=checked.get("source_text", previous["source_text"]))
            # A verified direct brand need not be omitted just because the
            # first model left it blank or guessed a different brand.
            direct_brands = {product.brand for product in state["direct"]}
            if len(direct_brands) == 1:
                brand = next(iter(direct_brands))
                field = next((field for field in combined if field["name"] == "品牌名称"), None)
                if field is None:
                    combined.insert(0, {"name": "品牌名称", "value": brand, "basis": "inferred", "source_text": "", "reason": ""})
            # Verify explicit model corrections first to establish relationship
            # scope for attributes. Predicted brand alone never scopes it.
            if not state["direct"]:
                pool = _identity_pool(products, combined)
            relationship_pool = pool
            if state["direct"] and len(state["direct"]) == 1:
                relationship_pool = state["direct"]
            item_patches = []
            for field in sorted(combined[:MAX_FIELDS], key=lambda value: value["name"] != "型号名称"):
                checked = next((value for value in review_fields if value.get("name") == field["name"]), {})
                decision = self._verify_field(text, item, field, checked, state, relationship_pool, products,
                                              allowed, route_candidates[item["id"]])
                patch = decision.pop("patch", None)
                narrowed = decision.pop("relationship_keys", None)
                if narrowed:
                    relationship_pool = [product for product in products if product.key in narrowed]
                if patch and any(patch[0] < end and patch[1] > start for start, end, _ in item_patches):
                    decision.update(status="rejected", reason="字段修改范围重叠，保留原文")
                    patch = None
                if patch:
                    item_patches.append(patch)
                item["fields"].append(decision)
            accepted = [field for field in item["fields"] if field["status"] in {"accepted", "unchanged"}]
            withheld = [field for field in item["fields"] if field["status"] in {"uncertain", "rejected"}]
            item["brands"] = sorted({product.brand for product in pool})
            item["candidate_count"] = len(pool)
            item["brand"] = next((field["value"] for field in accepted if field["name"] == "品牌名称"), "")
            item["source"] = [location for field in accepted for location in field["source"]][:4]
            if item_patches:
                item.update(status="partial" if withheld else "corrected", reason="部分字段已通过核验" if withheld else "字段已通过目录核验")
                patches.extend(item_patches)
            elif accepted:
                item.update(status="already_named", reason="已核验字段保持原表述，其余字段保留")
            else:
                item.update(status="ambiguous" if len(item["brands"]) > 1 else "unknown", reason="没有可采用的字段，保留此片段")
            if accepted:
                successes.append({"brand": item["brand"], "model": item["text"], "match_scope": "fields",
                                  "compatible_model_count": len(pool), "source": item["source"]})
        final = text
        for start, end, replacement in sorted(patches, key=lambda patch: (patch[0], patch[1]), reverse=True):
            final = final[:start] + replacement + final[end:]
        result.update(normalized_text=final, changed=final != text, status="completed" if final != text else "unchanged",
                      mentions=items, matches=successes,
                      reason="模型草案已逐字段核验；仅采用有目录和原文依据的修改" if final != text else "模型建议未通过核验或原表述已完整，原文保留")
        return result

    def _verify_field(self, text, item, field, checked, state, pool, products, allowed, shown_keys):
        name, value = field["name"], field["value"]
        decision = {**field, "status": "uncertain", "reason": "信息不足，保留原文", "source": []}
        if name not in allowed or name.endswith("ID") or not value:
            return {**decision, "status": "rejected", "reason": "字段不在当前目录的可补名称/属性范围内"}
        if checked.get("decision") == "reject":
            return {**decision, "status": "rejected", "reason": "目录校正阶段明确拒绝此字段"}
        if checked.get("decision") == "uncertain":
            return {**decision, "reason": "目录校正阶段未确认此字段"}
        selected = checked.get("candidate_ids", [])
        if (not isinstance(selected, list) or any(not isinstance(key, str) or key not in shown_keys for key in selected)):
            return {**decision, "status": "rejected", "reason": "模型引用的目录记录无效"}
        span = _find_source(item, field, value)
        original_model = state["model_source"]
        if name == "型号名称":
            matches = [product for product in pool if _canonical(product, name, value) is not None]
            if not matches:
                return {**decision, "status": "rejected", "reason": "型号不在目录或与原文候选关系冲突"}
            if len({product.brand_id for product in pool}) > 1:
                return {**decision, "reason": "原文仍存在多个品牌，模型选择不能强行消歧"}
            direct_exact = bool(state["direct"] and any(_key(original_model) in {_key(product.model), _key(product.core())} for product in matches))
            if not direct_exact and checked.get("decision") != "accept":
                return {**decision, "reason": "型号修正尚未经过带候选的语义核对"}
            if not _numeric_compatible(original_model, matches[0].model):
                return {**decision, "status": "rejected", "reason": "型号修正改变了原文数字或版本条件"}
            if not state["direct"] and not _semantic_anchor(original_model, matches[0]):
                return {**decision, "reason": "草案型号虽在目录，但缺少与原文关联的数值或名称证据"}
            if re.search(r"第?[一二两三四五六七八九十]+代", item["text"].replace(original_model, "", 1)):
                return {**decision, "reason": "原文还有未被型号片段覆盖的代际条件"}
            if set(_numbers(matches[0].model)) - set(_numbers(original_model)):
                return {**decision, "reason": "标准型号增加了原文未给出的年份、尺寸或代际，暂不补齐"}
            if span is None:
                span = _find_source(item, {"source_text": original_model}, "")
            if span is None or _negative_or_range(text, span) != "equal":
                return {**decision, "reason": "缺少明确型号修改位置或涉及否定/范围"}
            canonical = matches[0].model
            # Brand is inserted by its own independently validated field.
            if canonical.startswith(matches[0].brand) and not text[span[0]:span[1]].startswith(matches[0].brand):
                canonical = canonical[len(matches[0].brand):].lstrip()
            patch = (*span, canonical) if text[span[0]:span[1]] != canonical else None
            return {**decision, "value": matches[0].model, "status": "accepted" if patch else "unchanged",
                    "reason": "型号与目录及原文条件一致", "source": _proof(matches, name, value), "patch": patch,
                    "relationship_keys": {product.key for product in matches}}
        if name == "品牌名称":
            compatible = state["direct"] or pool
            brands = {product.brand for product in compatible}
            if len(brands) != 1 or value not in brands:
                return {**decision, "reason": "原文或型号关系没有唯一支持该品牌"}
            if not state["direct"] and checked.get("decision") != "accept":
                return {**decision, "reason": "语义补全品牌尚未通过候选核对"}
            product = compatible[0]
            if not state["direct"] and not _semantic_anchor(original_model, product):
                return {**decision, "reason": "模型猜测与原文没有可核验的名称或数值关联"}
            if not _numeric_compatible(original_model, product.model):
                return {**decision, "status": "rejected", "reason": "品牌依据的型号与原文条件冲突"}
            before = text[:item["start"]]
            if re.search(r"第?[一二两三四五六七八九十]+代", item["text"].replace(original_model, "", 1)):
                return {**decision, "reason": "原文的代际条件尚未与目录核对"}
            if any(re.search(re.escape(other.brand) + r"\s*(?:的\s*)?$", before) for other in products if other.brand != value):
                return {**decision, "status": "rejected", "reason": "相邻原文已明确另一个品牌"}
            already = compact(item["text"]).startswith(compact(value)) or re.search(re.escape(value) + r"\s*(?:的\s*)?$", before)
            if not already and checked.get("decision") == "accept":
                selected = checked.get("candidate_ids", [])
                if selected and (not isinstance(selected, list) or not all(isinstance(key, str) and key in shown_keys for key in selected)):
                    return {**decision, "status": "rejected", "reason": "模型引用的目录记录无效"}
            return {**decision, "status": "unchanged" if already else "accepted", "reason": "完整候选关系支持唯一品牌",
                    "source": _proof(compatible, name, value), "patch": None if already else (item["start"], item["start"], value)}
        if not pool:
            return {**decision, "reason": "尚未确定可核验的型号关系"}
        matches = [product for product in pool if _canonical(product, name, value) is not None]
        if not matches:
            return {**decision, "status": "rejected", "reason": "字段值不属于该品牌型号的目录关系"}
        canonical = _canonical(matches[0], name, value)
        is_attribute = any(name in product.attributes for product in products)
        if is_attribute and span is None:
            return {**decision, "reason": "用户未表达该属性，不能从多个可选值中代选"}
        if not is_attribute:
            values = {option for product in pool for option in product.values(name)}
            if values != {canonical}:
                return {**decision, "reason": "类目或系列未由所有兼容记录共同确定"}
            if span is None or original_model in text[span[0]:span[1]] or text[span[0]:span[1]] in original_model:
                return {**decision, "value": canonical, "status": "accepted", "reason": "目录可推导该字段；仅回填结构化结果，不覆盖型号或冗余插入问句",
                        "source": _proof(matches, name, canonical)}
        if span is not None and set(_numbers(text[span[0]:span[1]])) != set(_numbers(canonical)):
            return {**decision, "status": "rejected", "reason": "属性规范化改变了原文数值，保留原文"}
        polarity = _negative_or_range(text, span)
        if polarity != "equal":
            return {**decision, "value": canonical, "status": "unchanged", "polarity": polarity,
                    "reason": "原文的否定或范围条件保留，不作为等值需求或改写", "source": _proof(matches, name, canonical)}
        if not all(_canonical(product, name, value) is not None for product in pool):
            return {**decision, "reason": "属性只属于部分候选型号，关系尚未确定"}
        if _key(text[span[0]:span[1]]) != _key(canonical) and checked.get("decision") != "accept":
            return {**decision, "reason": "属性错字或别名规范化尚未通过模型校正"}
        patch = (*span, canonical) if text[span[0]:span[1]] != canonical else None
        return {**decision, "value": canonical, "status": "accepted" if patch else "unchanged",
                "reason": "字段值和型号属性关系已核验；不代表库存或具体 SKU 组合", "source": _proof(matches, name, canonical), "patch": patch}
