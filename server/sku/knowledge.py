"""Reusable, product-scoped catalog knowledge for parsed model mentions."""
from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
import re
from typing import TYPE_CHECKING
import unicodedata

if TYPE_CHECKING:
    from .normalizer import Product


MAX_CANDIDATES = 24
_SPACE_RE = re.compile(r"\s+")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_SIZE_RE = re.compile(r'(?<![\d.])\d+(?:\.\d+)?\s*(?:英寸|寸|inches\b|inch\b|["″])', re.I)
_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}\s*(?:年\s*)?(?:款|版)?(?!\d)")
_LABELED_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}\s*(?:年\s*(?:款|版)?|款|版)(?!\w)")
_PARENS_RE = re.compile(r"\([^()]*\)")
_METADATA_SEPARATORS_RE = re.compile(r"[\s,;/|+·:_\-]*")


def _text(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip()


def _normalized(value: str) -> str:
    return _SPACE_RE.sub("", _text(value))


def _base_model(value: str) -> str:
    """Remove only year/size metadata; retain variant parentheses and words."""
    text = _text(value)

    def metadata(match: re.Match) -> str:
        content = match.group()[1:-1]
        remainder = _YEAR_RE.sub("", _SIZE_RE.sub("", content))
        return " " if _METADATA_SEPARATORS_RE.fullmatch(remainder) else match.group()

    previous = None
    while previous != text:
        previous, text = text, _PARENS_RE.sub(metadata, text)
    text = _SIZE_RE.sub(" ", text)
    text = _LABELED_YEAR_RE.sub(" ", text)
    return _SPACE_RE.sub("", text).strip()


def _lexical(value: str) -> str:
    return "".join(char for char in value if char.isalnum() or char == "+")


def _without_brand(value: str, brand: str) -> str:
    if brand and value.startswith(brand) and len(value) > len(brand):
        # A one-letter synthetic brand must not turn an unrelated word into a model.
        if len(brand) > 1 or not (brand[-1:].isascii() and value[len(brand):len(brand) + 1].isalpha()):
            return value[len(brand):].lstrip("-_:·")
    return value


@dataclass(frozen=True, slots=True)
class _Form:
    full: str
    base: str
    lexical: str
    numbers: tuple[str, ...]
    characters: frozenset[str]

    @classmethod
    def of(cls, value: str) -> _Form:
        full, base = _normalized(value), _base_model(value)
        lexical = _lexical(base)
        return cls(full, base, lexical, tuple(_NUMBER_RE.findall(base)), frozenset(lexical))


@dataclass(frozen=True, slots=True)
class _Entry:
    product: Product
    brand: str
    forms: tuple[_Form, ...]


def _number_distance(query: _Form, target: _Form) -> int:
    if query.numbers == target.numbers:
        return 0
    if not query.numbers or not target.numbers:
        return 1
    if set(query.numbers).issubset(target.numbers) or set(target.numbers).issubset(query.numbers):
        return 1
    return 2


def _similarity(query: _Form, target: _Form) -> tuple[int, int, float] | None:
    """Exact, metadata-free, literal, then general Unicode spelling similarity."""
    if query.full == target.full:
        return 0, 0, 1.0
    if query.base and query.base == target.base:
        return 1, 0, 1.0
    # A bare model number needs the complete token; 1111 cannot recall iPhone 11.
    numeric = bool(re.fullmatch(r"[0-9]+", query.full))
    if numeric and query.full not in target.numbers:
        return None
    left, right = query.lexical, target.lexical
    if not left or not right:
        return None
    number_distance = _number_distance(query, target)
    # Whole numeric tokens keep model 7 ahead of model 70. Source text may
    # contain extra capacity/quantity tokens, so containment works both ways.
    literal = ((left in right and set(query.numbers).issubset(target.numbers))
               or (right in left and set(target.numbers).issubset(query.numbers)))
    if literal and (numeric or min(len(left), len(right)) >= 2):
        return 2, number_distance, min(len(left), len(right)) / max(len(left), len(right))
    shortest, longest = min(len(left), len(right)), max(len(left), len(right))
    threshold = 0.5 if shortest <= 3 else 0.6
    if (shortest < 2 or not query.characters.intersection(target.characters)
            or 2 * shortest / (shortest + longest) < threshold):
        return None
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    if matcher.quick_ratio() < threshold:
        return None
    ratio = matcher.ratio()
    return (3, number_distance, ratio) if ratio >= threshold else None


class ProductKnowledgeIndex:
    """Rank full-catalog model evidence without borrowing attributes across products.

    ``model_queries`` are primary; ``source`` is a fallback search route unless
    the interpreter explicitly supplied no model clues (attributes/brand only).
    Each query contributes its strongest matching tier: exact/base siblings,
    otherwise literal matches, otherwise fuzzy matches. Brand hints and variant
    constraints rank candidates; brand-only requests use exact brand hints.
    Attributes never participate in retrieval.
    """

    def __init__(self, products: tuple[Product, ...]):
        self._brands = tuple(sorted({product.brand for product in products if product.brand},
                                    key=lambda brand: (_normalized(brand), brand)))
        self._brand_keys = tuple(sorted({_normalized(brand) for brand in self._brands},
                                        key=lambda brand: (-len(brand), brand)))
        self._attribute_names = tuple(sorted({name for product in products for name in product.attributes}))
        entries = []
        for product in products:
            brand, full = _normalized(product.brand), _normalized(product.model)
            core = _without_brand(full, brand)
            aliases = dict.fromkeys((product.model, core, brand + core))
            forms = tuple(dict.fromkeys(_Form.of(alias) for alias in aliases if alias))
            entries.append(_Entry(product, brand, forms))
        self._entries = tuple(entries)

    @property
    def brands(self) -> list[str]:
        """Return the catalog's distinct brand labels, with no attribute vocabulary."""
        return list(self._brands)

    def _queries(self, mention: dict) -> list[tuple[int, tuple[_Form, ...]]]:
        queries = []
        seen = set()
        primary = mention.get("model_queries", [])
        if not isinstance(primary, list):
            primary = []
        source = _normalized(mention.get("source", ""))
        if re.fullmatch(r"[0-9]+", source):
            primary = [source]
        values = [(0, value) for value in primary]
        if primary or "model_queries" not in mention:
            values.append((1, mention.get("source", "")))
        for origin, value in values:
            if not isinstance(value, str):
                continue
            full = _normalized(value)
            if not full or full in seen:
                continue
            seen.add(full)
            # Keep aliases in one query group, so a weaker alias cannot add
            # fuzzy noise after the same query already matched exactly.
            aliases = [value]
            for brand in self._brand_keys:
                stripped = _without_brand(full, brand)
                if stripped != full:
                    aliases.append(stripped)
            queries.append((origin, tuple(dict.fromkeys(_Form.of(alias) for alias in aliases))))
        return queries

    def _rank(self, mention: dict) -> list[tuple[tuple, _Entry]]:
        queries = self._queries(mention)
        numeric = bool(re.fullmatch(r"[0-9]+", _normalized(mention.get("source", ""))))
        hints = {_normalized(value) for value in mention.get("brand_hints", []) if isinstance(value, str)}
        if not queries and hints:
            return sorted([((0, 2, 0, 0, 0, -1, entry.product.key), entry)
                           for entry in self._entries if entry.brand in hints], key=lambda item: item[0])
        constraints = tuple(_lexical(_normalized(value)) for value in mention.get("variant_constraints", [])
                            if isinstance(value, str) and _lexical(_normalized(value)))
        selected = {}
        for origin, forms in queries:
            if origin and selected:
                break  # Original text is useful only when clean queries did not recall a model.
            matches = []
            for entry in self._entries:
                best = None
                for query in forms:
                    for target in entry.forms:
                        match = _similarity(query, target)
                        if match is not None:
                            tier, number_distance, similarity = match
                            score = tier, number_distance, -similarity
                            if best is None or score < best:
                                best = score
                if best is not None:
                    matches.append((best, entry))
            if not matches:
                continue
            best_tier = min(score[0] for score, _ in matches)
            # Full and metadata-only matches form one family. Literal variant
            # siblings stay together when there is no exact/base family.
            tier_limit = 2 if numeric else max(1, best_tier)
            best_numbers = min(score[1] for score, _ in matches if score[0] <= tier_limit)
            for score, entry in matches:
                if score[0] > tier_limit or (best_tier == 3 and score[1] != best_numbers):
                    continue
                variant_hits = sum(any(value in _lexical(form.full) for form in entry.forms) for value in constraints)
                rank = (origin, score[0], score[1], -variant_hits, score[2], -(entry.brand in hints), entry.product.key)
                previous = selected.get(entry.product.key)
                if previous is None or rank < previous[0]:
                    selected[entry.product.key] = (rank, entry)
        return sorted(selected.values(), key=lambda item: item[0])

    def _candidate(self, product: Product) -> dict:
        return {
            "candidate_id": product.key,
            "brand": product.brand,
            "model": product.model,
            "series": product.series,
            "category": product.category,
            "fields": dict(product.names),
            "attributes": {name: sorted(values) for name, values in product.attributes.items()},
            "source": [dict(location) for location in product.sources],
            "missing_attribute_fields": [name for name in self._attribute_names if not product.attributes.get(name)],
        }

    def retrieve(self, mentions: list[dict]) -> list[dict]:
        """Preserve mention keys and attach product-specific knowledge.

        ``candidate_count`` counts returned products; ``candidate_total`` counts
        the complete matching pool. ``alternative_models`` contains each omitted
        product's model label, including repeated labels for distinct identities.
        Exact/base siblings from the best query route may exceed the usual 24.
        """
        output = []
        for mention in mentions:
            ranked = self._rank(mention)
            strong_count = (sum(score[0] == ranked[0][0][0] and score[1] <= 1 for score, _ in ranked)
                            if ranked else 0)
            limit = max(MAX_CANDIDATES, strong_count)
            selected, omitted = ranked[:limit], ranked[limit:]
            output.append({
                **mention,
                "candidates": [self._candidate(entry.product) for _, entry in selected],
                "candidate_count": len(selected),
                "candidate_total": len(ranked),
                "truncated": bool(omitted),
                "alternative_models": [entry.product.model for _, entry in omitted],
            })
        return output
