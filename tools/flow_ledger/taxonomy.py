"""正交消费类目与商户归一引擎。

职责：
  - 为每条流水计算 `merchant_norm`（规范商户名）、`spend_category`、`spend_subcategory`、`tags`、`category_basis`、`taxonomy_version`；
  - 与 `classification`（报销/资金属性）正交：例如实验室聚餐可以同时是 `classification=已登记报销` 和 `spend_category=餐饮美食`；
  - 优先级：人工分类（`category_basis`以“人工”开头） > 关联平台订单明细（`order_items`） > 本地`taxonomy.local.json` > 仓库`data/spend_taxonomy.json`；
  - 全部规则为声明式数据，便于持续迭代而不破坏历史人工决定。
"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from .store import REPO, FlowError, extract_effective_merchant

TAXONOMY_SCHEMA = 'spend-taxonomy.v1'


def load_taxonomy(home: Path) -> dict:
    base = json.loads((REPO / 'data' / 'spend_taxonomy.json').read_text(encoding='utf-8'))
    local_path = home / 'taxonomy.local.json'
    if local_path.is_file():
        local = json.loads(local_path.read_text(encoding='utf-8'))
        if local.get('schema') != TAXONOMY_SCHEMA:
            raise FlowError(f'{local_path}: schema应为{TAXONOMY_SCHEMA}')
        base['rules'] = list(local.get('rules', [])) + base['rules']
        base['merchant_aliases'] = list(local.get('merchant_aliases', [])) + base.get('merchant_aliases', [])
        base['version'] = f'{base["version"]}+local{local.get("version", "")}'
    return base


def normalize_merchant(flow: dict, aliases: list[dict]) -> str:
    """还原并归一商户名：去掉分店括号与掩码前缀，优先命中商户别名表。"""
    eff = extract_effective_merchant(flow)
    blob = f'{eff} {flow.get("counterparty", "")} {flow.get("description", "")} {flow.get("note", "")}'
    for item in aliases:
        needle = item.get('match') or ''
        if needle and needle in blob:
            return item['norm']
    if not eff:
        return ''
    # 去掉门店后缀（如“卡旺卡(合肥立基大厦店)外卖订单” → “卡旺卡”）
    short = re.sub(r'[（(][^）)]*店[^）)]*[）)].*$', '', eff).strip()
    short = re.sub(r'丨.*$', '', short).strip()
    return (short or eff)[:40]


def _match_when(flow: dict, when: dict, search_blob: str) -> bool:
    if not when:
        return True
    if 'class_in' in when and flow.get('classification') not in when['class_in']:
        return False
    if 'direction_in' in when and flow.get('direction') not in when['direction_in']:
        return False
    if 'kind_in' in when and flow.get('kind') not in when['kind_in']:
        return False
    if 'channel_in' in when and flow.get('channel') not in when['channel_in']:
        return False
    if 'text_any' in when:
        if not when['text_any'].search(search_blob):
            return False
    if 'not_text_any' in when:
        if when['not_text_any'].search(search_blob):
            return False
    return True


def run(flows: list[dict], taxonomy: dict, *, orders: list[dict] = (), order_items: list[dict] = (),
        order_links: list[dict] = ()) -> dict:
    """对全部流水计算消费类目与规范商户名；保留`category_basis`以“人工”开头的决定。"""
    aliases = taxonomy.get('merchant_aliases') or []
    rules = taxonomy.get('rules') or []
    compiled = []
    for rule in rules:
        when = dict(rule.get('when') or {})
        for key in ('text_any', 'not_text_any'):
            if key in when:
                words = [re.escape(word.lower()) for word in when[key] if word]
                when[key] = re.compile('|'.join(words) if words else '(?!)')
        compiled.append((rule, when))
    version = str(taxonomy.get('version', '1'))

    # 建 flow_id -> order/order_items 索引，平台订单若已明确商品类目则优先继承
    order_by_id = {o['order_id']: o for o in orders}
    items_by_order = defaultdict(list)
    for it in order_items:
        items_by_order[it['order_id']].append(it)
    flow_to_orders = defaultdict(list)
    for lk in order_links:
        if lk.get('flow_id') and lk.get('order_id') in order_by_id:
            flow_to_orders[lk['flow_id']].append(order_by_id[lk['order_id']])

    counts: Counter = Counter()
    personal_total = 0
    personal_categorized = 0
    for f in flows:
        m_norm = normalize_merchant(f, aliases)
        f['merchant_norm'] = m_norm
        if (f.get('category_basis') or '').startswith('人工'):
            counts[f.get('spend_category') or '未分类'] += 1
            if f.get('classification') == '个人' and f.get('direction') == '支出' and not f.get('dup_of'):
                personal_total += 1
                if f.get('spend_category') and f.get('spend_category') != '未分类':
                    personal_categorized += 1
            continue

        # 先看是否关联了已结构化的平台订单
        linked_ords = flow_to_orders.get(f['flow_id'], [])
        assigned = False
        if linked_ords and f.get('classification') not in {'资金扣款重复', '内部转账', '还款', '投资理财', '退款'}:
            ord0 = linked_ords[0]
            its = items_by_order.get(ord0['order_id'], [])
            cats = [i['spend_category'] for i in its if i.get('spend_category')]
            subs = [i['spend_subcategory'] for i in its if i.get('spend_subcategory')]
            cat = cats[0] if len(set(cats)) == 1 else (ord0.get('spend_category') or '')
            sub = subs[0] if len(set(subs)) == 1 else (ord0.get('spend_subcategory') or '')
            if cat:
                f['spend_category'] = cat
                f['spend_subcategory'] = sub or cat
                f['tags'] = ';'.join(dict.fromkeys([ord0.get('platform', ''), '平台订单']))
                f['category_basis'] = f'订单:{ord0["order_id"]}'
                f['taxonomy_version'] = version
                assigned = True

        if not assigned:
            blob = ' '.join([
                m_norm, f.get('counterparty') or '', f.get('description') or '',
                f.get('note') or '', f.get('channel') or '',
            ]).lower()
            for rule, when in compiled:
                if _match_when(f, when, blob):
                    f['spend_category'] = rule['category']
                    f['spend_subcategory'] = rule.get('subcategory', '')
                    f['tags'] = ';'.join(rule.get('tags') or [])
                    f['category_basis'] = f'规则:{rule["id"]}'
                    f['taxonomy_version'] = version
                    assigned = True
                    break
        if not assigned:
            f['spend_category'] = '未分类'
            f['spend_subcategory'] = '待识别'
            f['tags'] = ''
            f['category_basis'] = '缺省'
            f['taxonomy_version'] = version

        counts[f['spend_category']] += 1
        if f.get('classification') == '个人' and f.get('direction') == '支出' and not f.get('dup_of'):
            personal_total += 1
            if f['spend_category'] != '未分类':
                personal_categorized += 1

    coverage = round(personal_categorized / personal_total * 100, 1) if personal_total else 100.0
    return {
        'taxonomy_version': version,
        'counts': dict(counts.most_common()),
        'personal_spend_rows': personal_total,
        'personal_categorized_rows': personal_categorized,
        'personal_coverage_pct': coverage,
    }
