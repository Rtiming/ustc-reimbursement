"""按规则表给流水分类（报销与资金属性维度）。规则是数据：仓库data/flow_rules.json＋流水处rules.local.json。

条件（when里的键，全部满足才命中）：
  linked / dup：已归到台账 / 是资金扣款重复；
  kind_in、direction_in：流水类型、方向在列表里；
  counterparty_in：owner、members、school、merchants、ecommerce之一（同时检查银行附言解出的真实对手）；
  text_any / not_text_any：{fields:[...], words:[...]}；
  amount_min、amount_max：金额范围（含端点）；
  is_person_transfer：非商户/机构的个人转账、群红包、跨行给个人汇款。
"""
from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path

from .store import REPO, FlowError, extract_effective_merchant, money, owner_names

RULES_SCHEMA = 'flow-rules.v1'
ORG_SUFFIX = re.compile(
    r'(?:公司|商贸|科技|店铺|百货|超市|餐厅|饭店|酒店|宾馆|医院|大学|学院|银行|基金|商户|平台|'
    r'网络|传媒|工作室|服务部|专卖店|门诊|药房|书店|商城|航空|旅行社|集团|协会|中心|有限|专户|网点|支行|厂)$'
)
MERCHANT_DESC_HINTS = ('收钱码', '经营码', '二维码收款', '买单', '堂食', '外卖', '订单', '门店', '商品')


def load_rules(home: Path) -> dict:
    base = json.loads((REPO / 'data' / 'flow_rules.json').read_text(encoding='utf-8'))
    local_path = home / 'rules.local.json'
    if local_path.is_file():
        local = json.loads(local_path.read_text(encoding='utf-8'))
        if local.get('schema') != RULES_SCHEMA:
            raise FlowError(f'{local_path}: schema应为{RULES_SCHEMA}')
        return _merge_rules(base, local)
    return base


def _merge_rules(base, local):
    base = dict(base)
    if local:
        base['classify'] = list(local.get('classify', [])) + base['classify']
        for key in ('school_names', 'ecommerce_names', 'merchants', 'merchant_exclude'):
            if local.get(key):
                base[key] = list(dict.fromkeys(base.get(key, []) + local.get(key, [])))
        base['version'] = f'{base["version"]}+local{local.get("version", "")}'
        if local.get('school_status'):
            base['school_status'] = local['school_status'] + base['school_status']
    return base


def merchant_names(view: dict, rules: dict, owner_set: set[str] | None = None) -> list[str]:
    """报销商家清单：现有台账付款的收款方、AI费用的商家，加规则里写明的。"""
    names = set(rules.get('merchants', []))
    for p in view['payments']:
        names.add(p.get('payee', ''))
    for e in view['ai_expenses']:
        names.add(e.get('vendor', ''))
    exclude = rules.get('merchant_exclude', [])
    skip_names = {'本人'} | set(owner_set or ())
    cleaned = set()
    for name in names:
        name = re.split(r'[（(/／]', name or '', maxsplit=1)[0].strip()
        if len(name) >= 2 and name not in skip_names and not any(x in name for x in exclude):
            cleaned.add(name)
    return sorted(cleaned)


def _names(group: str, ctx: dict) -> list[str]:
    return ctx['groups'].get(group, [])


def _cond_counterparty_in(flow, value, ctx):
    counterparty = (flow.get('counterparty') or '').strip()
    eff = ctx['effective']
    # 同时看counterparty、description和银行附言还原出的真实商户，避免建行掩码户名漏判
    text = ctx['party_text']
    for name in _names(value, ctx):
        if not name:
            continue
        if value == 'owner':
            # 本人互转只看交易对方与附言明确标明本人，避免“某人报…”的学校报销摘要误命中
            owner_text = f'{counterparty} {eff}'
            if name in owner_text or f'支付宝-{name}' in (flow.get('note') or ''):
                return True
            continue
        if name in text:
            return True
        if value == 'merchants' and len(counterparty) >= 4 and counterparty in name:
            return True
    return False


def _cond_is_person_transfer(flow, value, ctx) -> bool:
    if not value:
        return True
    cp = (flow.get('counterparty') or '').strip()
    desc = (flow.get('description') or '').strip()
    note = (flow.get('note') or '').strip()
    kind = flow.get('kind', '')
    # 群红包/QQ红包明确是个人往来
    if any(w in cp or w in desc for w in ('发出群红包', 'QQ红包', '发给', '微信红包')):
        return True
    # 商户收款码不属于亲友转账
    if any(h in desc or h in note for h in MERCHANT_DESC_HINTS):
        return False
    # 若对方以公司/机构/商店结尾，不视为私人转账
    eff = ctx['effective']
    if ORG_SUFFIX.search(cp) or ORG_SUFFIX.search(eff):
        return False
    if kind == '转账':
        return True
    if flow.get('channel') == '银行直付' and any(k in desc for k in ('跨行转出', '跨行汇出', '跨行转入', '跨行汇入', '转账汇款')):
        return bool(cp)
    return False


def _text_condition(flow, spec, ctx):
    fields, pattern, positive = spec
    if fields not in ctx['blobs']:
        ctx['blobs'][fields] = tuple(flow.get(k) or '' for k in fields)
    return bool(pattern and any(pattern.search(v) for v in ctx['blobs'][fields])) == positive


CONDITIONS = {
    'linked': lambda f, v, c: (f['flow_id'] in c['linked']) == bool(v),
    'dup': lambda f, v, c: bool(f.get('dup_of')) == bool(v),
    'kind_in': lambda f, v, c: f.get('kind') in v,
    'direction_in': lambda f, v, c: f.get('direction') in v,
    'counterparty_in': _cond_counterparty_in,
    'text_any': _text_condition,
    'not_text_any': _text_condition,
    'amount_min': lambda f, v, c: (money(f.get('amount')) or Decimal(0)) >= Decimal(v),
    'amount_max': lambda f, v, c: (money(f.get('amount')) or Decimal(0)) <= Decimal(v),
    'is_person_transfer': _cond_is_person_transfer,
}


def run(flows: list[dict], links: list[dict], view: dict, config: dict, rules: dict) -> dict:
    """每次按当前规则重算；人工定的（class_basis以“人工”开头）不动。"""
    members = sorted({p['_payer'] for p in view['payments'] if p['_payer']} |
                     {r.get('user', '') for r in view['ai_expenses'] if r.get('user')} |
                     set(config.get('members', [])))
    owners = owner_names(config)
    ctx = {'linked': {l['flow_id'] for l in links},
           'groups': {'owner': sorted(owners), 'members': [m for m in members if m not in owners],
                      'school': rules.get('school_names', []), 'merchants': merchant_names(view, rules, owners),
                      'ecommerce': rules.get('ecommerce_names', [])}}
    compiled = []
    for rule in rules['classify']:
        unknown = set(rule.get('when', {})) - set(CONDITIONS)
        if unknown:
            raise FlowError(f'规则{rule.get("id")}有未知条件{sorted(unknown)}')
        checks = []
        for key, value in rule.get('when', {}).items():
            if key in ('text_any', 'not_text_any'):
                words = value['words']
                pattern = re.compile('|'.join(map(re.escape, words))) if words else None
                checks.append((_text_condition, (tuple(value['fields']), pattern, key == 'text_any')))
            else:
                checks.append((CONDITIONS[key], value))
        compiled.append((rule,checks))
    counts: dict[str, int] = {}
    for f in flows:
        if f.get('class_basis', '').startswith('人工'):
            counts[f['classification']] = counts.get(f['classification'], 0) + 1
            continue
        ctx['effective'] = extract_effective_merchant(f)
        ctx['party_text'] = (
            f'{(f.get("counterparty") or "").strip()} {ctx["effective"]} {f.get("description", "")} {f.get("note", "")}'
        )
        ctx['blobs'] = {}
        for rule, checks in compiled:
            for cond, val in checks:
                if not cond(f, val, ctx):
                    break
            else:
                f['classification'], f['class_basis'], f['rule_version'] = rule['class'], f'规则{rule["id"]}', rules['version']
                break
        counts[f['classification']] = counts.get(f['classification'], 0) + 1
    return {'counts': counts, 'rule_version': rules['version'], 'merchants': len(ctx['groups']['merchants'])}
def preview_reclassify(flows, rules, local_rules, decisions, *, links=None, view=None, config=None):
    """重算副本，保留最后一次人工分类决定；金额按流水币种分别统计。"""
    merged = _merge_rules(rules, local_rules)
    last = {d['subject_id']: d for d in sorted(decisions, key=lambda r: r.get('at', ''))
            if d.get('subject_type') == 'flow_record' and d.get('field') == 'classification'}
    copies, protected = [], 0
    for f in flows:
        decision = last.get(f['flow_id'], {})
        if decision.get('action') == 'set' or (decision.get('action') != 'clear' and f.get('class_basis','').startswith('人工')):
            protected += 1
        else:
            copies.append(dict(f, class_basis=''))
    if links is None:
        links = [f for f in flows if f.get('classification') == '已登记报销']
    run(copies, links, view or {'payments': [], 'ai_expenses': []}, config or {}, merged)
    before = {f['flow_id']: f for f in flows}
    changes, amounts = [], {}
    for f in copies:
        old = before[f['flow_id']]
        if old.get('classification') == f['classification']:
            continue
        cur = f.get('currency') or 'CNY'
        amounts[cur] = amounts.get(cur, Decimal(0)) + (money(f.get('amount')) or Decimal(0))
        changes.append(dict(flow_id=f['flow_id'], before=old.get('classification',''), after=f['classification'],
                            amount=f.get('amount',''), currency=cur))
    return dict(affected_count=len(changes), affected_amount_by_currency={k: f'{v:.2f}' for k,v in amounts.items()},
                protected_count=protected, changes=changes, rule_version=merged['version'])
