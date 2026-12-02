"""学习可供复核的消费类目和商户别名，使用现有分类器的匹配语义进行影响模拟。"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from contextlib import nullcontext
from decimal import Decimal
from pathlib import Path

from . import taxonomy as engine
from .store import FlowError, fmt_money, money, now, read_csv, stable_id, write_json, write_lock

# 只列具有明确消费含义的名称。公司、人名、支付通道本身不能推断用途。
_SEMANTICS = [
    ('校园生活', '打印洗烘理发与生活服务', '快印 闪印 文印 图文印刷'),
    ('文体娱乐', '游戏影音与休闲旅游', '猫眼 虎林园 影城 电影院 动物园 水族馆'),
    ('通讯与订阅', '话费宽带与云服务', '金山wps canva'),
    ('餐饮美食', '快餐正餐与餐厅', '巴蜀人家 饭馆 烤肉 麻辣烫 小吃 面馆 烧烤 饺子 煲仔饭 餐馆'),
    ('超市生鲜', '便利店零食与生鲜', '锅圈食汇 食品店 食品商店 生鲜 超市 便利店'),
    ('饮品甜品', '咖啡奶茶与甜品', '奶茶 咖啡 茶饮 烘焙 蛋糕 面包房'),
    ('交通出行', '单车公交高速与充电', '停车场 公交 地铁'),
    ('差旅住宿', '酒店住宿与旅行平台', '宾馆 酒店 旅馆'),
    ('医疗健康', '医院门诊与购药', '大药房 药店 诊所 医院'),
    ('学习考试', '考试报名与图书资料', '书局 书店'),
    ('快递物流', '寄件与运费', '速递 快递'),
]
_GENERIC = {'快捷支付', '银联快捷', '财付通', '支付宝', '微信支付', '消费', '自助设备', '财付通(银联云闪付)'}
_UNKNOWN = {'', '未分类'}


def _manual(f):
    return (f.get('category_basis') or '').startswith('人工')


def _category(f):
    return (f.get('spend_category') or '', f.get('spend_subcategory') or '')


def _value(f):
    return abs(money(f.get('amount')) or Decimal(0))


def _prepared(flows, taxonomy):
    aliases = taxonomy.get('merchant_aliases', [])
    for f in flows:
        norm = engine.normalize_merchant(f, aliases)
        blob = ' '.join(
            [norm, *(f.get(k) or '' for k in ('counterparty', 'description', 'note', 'channel'))]
        ).lower()
        yield f, norm, blob


def _semantics(text):
    return {(cat, sub) for cat, sub, words in _SEMANTICS if any(w in text.lower() for w in words.split())}


def _rule(merchant, category, sub, classes):
    when = {'text_any': [merchant.lower()], 'direction_in': ['支出']}
    if classes:
        when['class_in'] = classes
    return dict(
        id=stable_id('learned', merchant, category, sub, *classes), category=category, subcategory=sub, when=when
    )


def _simulate(rule, merchant, rows):
    target = rule['category'], rule['subcategory']
    overrides = spill = count = manual_conflicts = 0
    total = Decimal(0)
    ids = []
    for i, (f, norm, blob) in enumerate(rows):
        when = rule['when']
        if (
            f.get('direction') not in when['direction_in']
            or merchant.lower() not in blob
            or ('class_in' in when and f.get('classification') not in when['class_in'])
        ):
            continue
        if _manual(f):
            manual_conflicts += _category(f) != target
            continue
        spill += norm != merchant or bool(f.get('dup_of'))
        if _category(f)[0] in _UNKNOWN:
            count += 1
            total += _value(f)
            ids.append(f.get('flow_id') or str(i))
        elif _category(f) != target or f.get('tags'):
            overrides += 1
    return dict(
        newly_categorized_rows=count,
        newly_categorized_amount=fmt_money(total),
        would_override_existing=overrides,
        unintended_matches=spill,
        matched_new_ids=ids,
        manual_conflicts=manual_conflicts,
        safe_auto_apply=bool(count and not overrides and not spill and not manual_conflicts),
    )


def _taxonomy_digest(taxonomy):
    rules = {key: taxonomy.get(key, []) for key in ('rules', 'merchant_aliases')}
    return hashlib.sha256(json.dumps(rules, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def propose_taxonomy_rules(
    flows: list[dict],
    taxonomy: dict,
    *,
    min_count: int = 2,
    min_total: Decimal = Decimal('50'),
    max_proposals: int = 30,
) -> dict:
    version_digest = _taxonomy_digest(taxonomy)
    rows = list(_prepared(flows, taxonomy))
    groups = defaultdict(list)
    for f, norm, _ in rows:
        if f.get('classification') == '个人' and f.get('direction') == '支出' and not f.get('dup_of'):
            groups[f.get('merchant_norm') or norm].append(f)
    proposals, review = [], []
    known_aliases = {a['match'] for a in taxonomy.get('merchant_aliases', [])}
    for merchant, group in groups.items():
        pending = [f for f in group if not _manual(f) and _category(f)[0] in _UNKNOWN]
        manual = {_category(f) for f in group if _manual(f) and _category(f)[0] not in _UNKNOWN}
        targets = [
            f
            for f in group
            if not _manual(f) and (_category(f)[0] in _UNKNOWN or (manual and _category(f) not in manual))
        ]
        if not targets:
            continue
        amount = sum((_value(f) for f in pending), Decimal(0))
        if not manual and len(pending) < min_count and amount < min_total:
            continue
        generic = not merchant or merchant in _GENERIC or len(merchant.strip()) < 2 or '*' in merchant
        choices = manual or _semantics(merchant)
        if not choices and not generic:
            # 仅在每笔都有语义证据且指向同一用途时从摘要和渠道推广到商户。
            signals = [_semantics(f'{f.get("description", "")} {f.get("channel", "")}') for f in targets]
            if all(len(s) == 1 for s in signals):
                choices = set.union(*signals)
        if generic or len(choices) != 1:
            review.append(
                dict(merchant_norm=merchant, rows=len(targets), amount=fmt_money(amount), reason='需要人工定类')
            )
            continue
        cat, sub = next(iter(choices))
        classes = sorted({f['classification'] for f in targets if f.get('classification')})
        rule = _rule(merchant, cat, sub, classes)
        impact = _simulate(rule, merchant, rows)
        aliases = []
        for raw in sorted({f.get('counterparty') or '' for f in group}):
            if len(raw) >= 3 and raw != merchant and merchant in raw and raw not in known_aliases:
                alias = dict(match=raw, norm=merchant)
                if all(
                    engine.normalize_merchant(f, [alias, *taxonomy.get('merchant_aliases', [])]) == norm
                    for f, norm, _ in rows
                ):
                    aliases.append(alias)
        proposals.append(
            dict(
                merchant_norm=merchant,
                spend_category=cat,
                spend_subcategory=sub,
                taxonomy_digest=version_digest,
                signal='人工标注' if manual else '商户语义',
                rule=rule,
                merchant_aliases=aliases,
                **impact,
            )
        )
    proposals.sort(
        key=lambda p: (not p['safe_auto_apply'], -Decimal(p['newly_categorized_amount']), p['merchant_norm'])
    )
    review.sort(key=lambda p: -Decimal(p['amount']))
    return dict(proposals=proposals[: max(0, max_proposals)], needs_manual=review)


def apply_proposals(home: Path, proposals: list[dict], *, apply: bool = False, device: str | None = None) -> dict:
    path = home / 'taxonomy.local.json'
    if apply and (not isinstance(device, str) or not device.strip()):
        raise FlowError('写入消费类目规则需要传入设备身份')
    with write_lock(home, device) if apply else nullcontext():
        local = (
            json.loads(path.read_text(encoding='utf-8'))
            if path.exists()
            else {'schema': engine.TAXONOMY_SCHEMA, 'version': 0, 'rules': [], 'merchant_aliases': []}
        )
        taxonomy = engine.load_taxonomy(home)
        version_digest = _taxonomy_digest(taxonomy)
        ids = {r['id'] for r in taxonomy['rules']}
        alias_names = {a['match'] for a in taxonomy.get('merchant_aliases', [])}
        csv_path = home / 'flow_records.csv'
        rows = list(_prepared(read_csv(csv_path), taxonomy)) if csv_path.exists() else None
        rules, aliases, occupied = [], [], set()
        for proposal in proposals:
            if proposal.get('taxonomy_digest') != version_digest:
                continue
            if not proposal.get('safe_auto_apply') or proposal.get('would_override_existing') != 0:
                continue
            merchant = proposal['merchant_norm']
            rule = proposal['rule']
            classes = rule['when'].get('class_in', [])
            if (
                classes != ['个人']
                or (apply and rows is None)
                or not merchant
                or rule != _rule(merchant, proposal['spend_category'], proposal['spend_subcategory'], classes)
                or rule['id'] in ids
            ):
                continue
            impact = proposal if rows is None else _simulate(rule, merchant, rows)
            hits = set(impact['matched_new_ids'])
            if not impact['safe_auto_apply'] or occupied & hits:
                continue
            occupied.update(hits)
            ids.add(rule['id'])
            rules.append(rule)
            for alias in proposal.get('merchant_aliases', []):
                if (
                    alias.get('norm') == merchant
                    and merchant in alias.get('match', '')
                    and alias['match'] not in alias_names
                    and rows is not None
                    and all(
                        engine.normalize_merchant(f, [alias, *taxonomy['merchant_aliases']]) == norm
                        for f, norm, _ in rows
                    )
                ):
                    alias_names.add(alias['match'])
                    aliases.append(alias)
        if rules:
            local.update(
                version=int(local['version']) + 1,
                rules=rules + local.get('rules', []),
                merchant_aliases=aliases + local.get('merchant_aliases', []),
            )
            if apply:
                local.setdefault('history', []).append(dict(version=local['version'], at=now(), device=device,
                    added_rule_ids=[rule['id'] for rule in rules], affected_rows=len(occupied),
                    would_override_existing=0, unintended_matches=0))
                write_json(path, local)
        return dict(
            applied=bool(apply and rules),
            version=local['version'],
            added_rules=len(rules),
            added_aliases=len(aliases),
            path=str(path),
        )
