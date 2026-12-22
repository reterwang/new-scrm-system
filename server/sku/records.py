"""求购表的记录格式：把一个商品的补全结果变成求购表的一行。

这部分规则从自由市场系统原样搬来，经过现场迭代，不要随意修改：
容量的各种写法如何展开、哪些字段进哪一列、「其他描述」放什么、什么情况下不写记录。
"""
from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone

from .message import normalize_other_description

# 求购表里由补全结果填充的属性列
ATTRIBUTES = ('颜色', '容量', '小型号', '网络制式', '网络模式', '购买渠道', '保修期', '剩余保修期', '其他描述')
_CATEGORY_FIELDS = ('类目', '类目名称', '一级类目名称', '二级类目名称', '三级类目名称')
_CATEGORIES = {'手机': '手机', '平板': '平板', '平板电脑': '平板'}

_CAPACITY_COMPONENT = r'\d+(?:\.\d+)?(?:\s*[GT]B?)?'
_CAPACITY_VALUE = rf'{_CAPACITY_COMPONENT}(?:\s*\+\s*{_CAPACITY_COMPONENT})?'
_CAPACITY_SEPARATOR = r'(?:\s*(?:或者|或|以及|及|和|[、/,;|])\s*|\s+)'
_UNKNOWN = {'未知', '不详', '未识别', '待确认', 'unknown', 'none', 'null', 'n/a', '-'}
_ACCEPTED_FIELD_STATUSES = {'', 'accepted', 'unchanged', 'generated'}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ''


def _known(value: object) -> str:
    value = _text(value)
    return '' if value.casefold() in _UNKNOWN else value


def _capacity_components(text: str) -> list[str]:
    """Resolve a shared unit within one memory dimension before expanding it."""
    if not re.fullmatch(rf'{_CAPACITY_COMPONENT}(?:{_CAPACITY_SEPARATOR}{_CAPACITY_COMPONENT})*', text):
        return []
    components = re.findall(r'(\d+(?:\.\d+)?)(?:\s*([GT])B?)?', text)
    units = {unit for _, unit in components if unit}
    if len(units) > 1 and any(not unit for _, unit in components):
        return []
    default_unit = next(iter(units)) if len(units) == 1 else 'G'
    return [number + (unit or default_unit) for number, unit in components]


def _capacity_choices(value: str) -> list[str]:
    """Expand capacity options after resolving shared units and RAM/storage roles."""
    text = unicodedata.normalize('NFKC', value).strip().upper()
    if not text or len(text) > 256:
        return []
    if text.count('+') <= 1:
        groups = [_capacity_components(part.strip()) for part in text.split('+')]
        if not all(groups) or (len(groups) == 2 and all(len(group) > 1 for group in groups)):
            return []
        choices = groups[0] if len(groups) == 1 else [
            ram + '+' + storage for ram in groups[0] for storage in groups[1]]
    else:
        if not re.fullmatch(rf'{_CAPACITY_VALUE}(?:{_CAPACITY_SEPARATOR}{_CAPACITY_VALUE})*', text):
            return []
        pairs = [match.group().split('+') for match in re.finditer(_CAPACITY_VALUE, text)]
        if any(len(pair) != 2 for pair in pairs):
            return []
        ram = _capacity_components('/'.join(pair[0].strip() for pair in pairs))
        storage = _capacity_components('/'.join(pair[1].strip() for pair in pairs))
        if not ram or not storage:
            return []
        choices = [left + '+' + right for left, right in zip(ram, storage)]
    return list(dict.fromkeys(choices))


def _capacity_variants(mention: dict) -> list[tuple[str, dict]]:
    """Expand only completed equal capacity values, sharing other requirements."""
    fields = mention.get('fields')
    if not isinstance(fields, list):
        return [('', mention)]
    capacity_fields = [field for field in fields if isinstance(field, dict)
                       and _text(field.get('name')) == '容量'
                       and _text(field.get('status')) in _ACCEPTED_FIELD_STATUSES
                       and (_text(field.get('polarity')) or 'equal') == 'equal'
                       and _known(field.get('value'))]
    choices = []
    for field in capacity_fields:
        values = _capacity_choices(_known(field.get('value')))
        if not values:
            return [('', mention)]
        choices.extend(value for value in values if value not in choices)
    if not choices:
        return [('', mention)]
    shared_fields = [field for field in fields if not any(field is item for item in capacity_fields)]
    return [(choice, {**mention, 'fields': [*shared_fields, {**capacity_fields[0], 'value': choice}]})
            for choice in choices]


def _cell_text(value: object) -> str:
    if isinstance(value, list):
        return ''.join(_cell_text(item) for item in value).strip()
    if isinstance(value, dict):
        return _text(value.get('text')) or _text(value.get('name'))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(int(value)) if float(value).is_integer() else str(value)
    return _text(value)


def _received_fields(received_ms: int) -> dict:
    received = datetime.fromtimestamp(received_ms / 1000, timezone(timedelta(hours=8)))
    return {'日期': round(received.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000),
            '时间': received.strftime('%H:%M:%S')}


def _mention_fields(mention: dict, received_ms: int, group: str, sync_key: str) -> dict | None:
    equal: dict[str, list[str]] = {}
    descriptions = [normalize_other_description(mention.get('other_description'))]
    fields = mention.get('fields')
    for field in fields if isinstance(fields, list) else []:
        if not isinstance(field, dict) or _text(field.get('status')) not in _ACCEPTED_FIELD_STATUSES:
            continue
        name, value = _text(field.get('name')), _known(field.get('value'))
        if not name:
            continue
        if name == '其他描述':
            value = normalize_other_description(value)
            if not value:
                continue
        polarity = _text(field.get('polarity')) or 'equal'
        if polarity != 'equal':
            label = {'exclude': '排除', 'range': '范围', 'any': '不限'}.get(polarity, '条件')
            descriptions.append(f'{name}（{label}）' + (f'：{value}' if value else ''))
        elif value and name in (*ATTRIBUTES, '品牌名称', '型号名称', *_CATEGORY_FIELDS):
            equal.setdefault(name, [])
            if value not in equal[name]:
                equal[name].append(value)

    def single(name: str) -> str:
        values = equal.get(name, [])
        if len(values) > 1:
            descriptions.append(f'{name}：' + ' / '.join(values))
        return values[0] if len(values) == 1 else ''

    brand = _known(mention.get('brand')) or single('品牌名称')
    model = _known(mention.get('model')) or single('型号名称')
    if not (brand or model or _known(mention.get('normalized_text'))):
        return None
    category = _CATEGORIES.get(_known(mention.get('category')), '')
    if not category:
        categories = {_CATEGORIES[value] for name in _CATEGORY_FIELDS for value in equal.get(name, [])
                      if value in _CATEGORIES}
        category = next(iter(categories)) if len(categories) == 1 else ''
    result = {**_received_fields(received_ms), 'uid': '私聊' if group == '私聊' else '', '群id': group,
              '类目': category, '品牌': brand, '型号': model,
              **{name: single(name) for name in ATTRIBUTES if name != '其他描述'}, '同步标识': sync_key}
    descriptions.extend(equal.get('其他描述', []))
    result['其他描述'] = '；'.join(dict.fromkeys(value for value in descriptions if value))
    if _text(mention.get('text')):
        result['原文描述'] = _text(mention['text'])
    return result
