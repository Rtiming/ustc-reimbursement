#!/usr/bin/env python3
"""按业务配置核对必要材料，输出缺件和条件；不修改原件、系统或说明。"""
import argparse
import json
from collections import defaultdict
from decimal import Decimal
from functools import lru_cache
from payment_evidence import amount, payment_requirement
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
READY = {'verified', 'native_verified', 'uploaded_verified', 'physical_ready', 'linked_original'}


@lru_cache(maxsize=1)
def default_rules():
    return json.loads((ROOT / 'data/material_rules.json').read_text(encoding='utf-8'))


AI_PROFILES = {'ai_service', 'ai_overseas_receipt', 'ordinary_goods'}
CLOSED_STAGES = {'submitted', 'paid', 'partial_paid', 'delivered', 'historical'}


def material_phase(progress, finance_stage='', received=''):
    if finance_stage:
        return finance_stage
    import re
    progress = progress or ''
    if '挂单' in progress:
        return 'supplement'
    if received or any(word in progress for word in ('已到账', '已归集', '已关联')):
        return 'paid'
    if re.search(r'已提交|已送交', progress) and '未提交' not in progress:
        return 'submitted'
    if '已交老师' in progress:
        return 'delivered'
    return 'preparation'


def ai_kind_of(context, profiles):
    if 'ordinary_goods' in profiles and 'ai_service' not in profiles:
        return 'GOODS'
    if context.get('ai_kind'):
        return context['ai_kind']
    for flag, kind in [('ai_monthly', 'RP'), ('ai_relay', 'RA'), ('ai_subscription', 'SUB'), ('ai_prepaid', 'DS')]:
        if context.get(flag):
            return kind
    return ''


def applicable_ai_rules(rules, profiles, kind, roles):
    for rule in rules['rules']:
        if not rule.get('ledger_codes') or profiles.intersection(rule.get('exclude_profiles', [])):
            continue
        if '*' not in rule['profiles'] and not profiles.intersection(rule['profiles']):
            continue
        if kind and rule.get('ai_kinds') and kind not in rule['ai_kinds']:
            continue
        if roles.intersection(rule.get('unless_roles', [])):
            continue
        yield rule


def audit(case, rules):
    if rules.get('configuration_status') == 'needs_confirmation':
        raise ValueError('材料规则尚未配置确认；先登记适用规范，不能将空规则当作材料齐全')
    context = case.get('material_context', {})
    profiles = set(context.get('profiles', []))
    if not profiles:
        raise ValueError('先指定material_context.profiles，不能用同一材料要求套所有业务')
    materials = case.get('materials', [])
    checks = []
    ai_profiles = profiles & AI_PROFILES
    kind = ai_kind_of(context, ai_profiles)
    verified_roles = {m.get('role') for m in materials if m.get('status') in READY}
    if context.get('consumption_invoice') is True and 'invoice' in verified_roles:
        verified_roles.add('consumption_invoice')
    active = {r['id'] for r in applicable_ai_rules(rules, ai_profiles, kind, verified_roles)} if ai_profiles else set()
    stage = material_phase(context.get('progress'), context.get('finance_stage', ''))
    for rule in rules['rules']:
        if ai_profiles:
            if context.get('awaiting_invoice') is True and 'ai_overseas_receipt' not in ai_profiles and (rule.get('ledger_codes') or profiles <= AI_PROFILES):
                continue
            if stage in CLOSED_STAGES and (rule.get('ledger_codes') or profiles <= AI_PROFILES):
                continue
            if rule.get('ledger_codes') and rule['id'] not in active:
                continue
            if profiles <= AI_PROFILES and rule.get('when_all') and not any(k in context for k in rule['when_all']):
                continue
        if profiles.intersection(rule.get('exclude_profiles', [])):
            continue
        if '*' not in rule['profiles'] and not profiles.intersection(rule['profiles']):
            continue
        conditions = rule.get('when_all', {})
        if any(k in context and context[k] != v for k, v in conditions.items()):
            continue
        unknown = [k for k in conditions if k not in context]
        roles = {rule['role'], *rule.get('alternative_roles', ())}
        matches = [m for m in materials if m.get('role') in roles]
        if ai_profiles and rule.get('ai_kinds') and not kind:
            unknown.append('ai_kind')
        if rule.get('alternative_roles'):
            verified = [m for m in matches if m.get('status') in READY and
                        (m.get('status') != 'linked_original' or m.get('original_claim_number'))]
            matches = verified or matches
        issue = None
        if unknown:
            issue = 'condition_unknown'
        elif not matches:
            issue = 'missing'
        elif any(m.get('status') not in READY for m in matches):
            issue = 'not_verified_or_not_ready'
        elif any(m.get('status') == 'linked_original' and not m.get('original_claim_number') for m in matches):
            issue = 'original_claim_number_missing'
        uncovered = []
        optional_uncovered = []
        expected = []
        if rule.get('coverage') == 'per_invoice':
            scope = case.get('invoices', {}).get('material_ids', [])
            details = case.get('invoices', {}).get('material_details', {})
            expected = [i for i in scope if payment_requirement(details.get(i, {}), profiles)[0]]
            ready = [m for m in matches if m.get('status') in READY
                     and m.get('evidence_type') in {'payment_screenshot', 'bank_receipt'}
                     and m.get('match_status') == 'verified']
            covered = {i for m in ready for i in m.get('invoice_ids', [])}
            uncovered = [i for i in expected if i not in covered]
            amounts = case.get('invoices', {}).get('material_amounts', {})
            allocated = defaultdict(Decimal)
            for m in ready:
                for part in m.get('allocations', []):
                    value = amount(part['amount'])
                    if value <= 0:
                        raise ValueError('付款分摊须为正金额')
                    allocated[part['invoice_id']] += value
            if amounts and set(amounts) == set(scope):
                uncovered = [i for i in expected if allocated[i] < Decimal(amounts[i])]
                optional_uncovered = [i for i in scope if i not in expected and allocated[i] < Decimal(amounts[i])]
            else:
                optional_uncovered = [i for i in scope if i not in expected and i not in covered]
            if scope and not expected:
                issue = None  # 全为明确例外费用时，不因未提供截图而报必需材料缺件。
            if not issue:
                if not scope:
                    issue = 'invoice_scope_unknown'
                elif len(set(scope)) != len(scope) or case.get('invoices', {}).get('count', len(scope)) != len(scope):
                    issue = 'invoice_scope_incomplete'
                elif any(set(m.get('invoice_ids', [])) != {a['invoice_id'] for a in m.get('allocations', [])} for m in ready):
                    issue = 'payment_binding_mismatch'
                elif covered - set(scope):
                    issue = 'payment_binding_outside_case'
                elif set(amounts) != set(scope) and (expected or ready):
                    issue = 'invoice_amount_scope_unknown'
                elif set(allocated) - set(scope):
                    issue = 'payment_binding_outside_case'
                elif any(allocated[i] > Decimal(amounts[i]) for i in scope if i in amounts):
                    issue = 'payment_overallocated'
                elif uncovered:
                    issue = 'payment_coverage_incomplete'
        checks.append({'rule_id': rule['id'], 'role': rule['role'], 'level': rule['level'],
                       'basis': rule['basis'], 'source': rule.get('source'),
                       'issue': issue, 'unknown_conditions': unknown,
                       'uncovered_invoice_ids': uncovered,
                       'optional_uncovered_invoice_ids': optional_uncovered,
                       'payment_required_invoice_count': len(expected) if rule.get('coverage') == 'per_invoice' else None,
                       'observed_statuses': [m.get('status') for m in matches],
                       'instruction': rule['instruction']})
    required = [x for x in checks if x['level'] == 'required' and x['issue']]
    suggested = [x for x in checks if x['level'] == 'suggested' and x['issue']]
    return {'case_id': case['case_id'], 'serial': case.get('serial'), 'profiles': sorted(profiles),
            'ready_for_material_delivery': not required, 'missing_or_pending': required,
            'suggestions': suggested, 'checks': checks, 'system_write': False,
            'note': '材料就绪与财务审批通过分别记录；文件存在不等于内容匹配或已上传。'}


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--case', type=Path, required=True)
    ap.add_argument('--rules', type=Path, default=ROOT/'data/material_rules.json')
    ap.add_argument('--output', type=Path, required=True)
    args = ap.parse_args()
    result = audit(json.loads(args.case.read_text()), json.loads(args.rules.read_text()))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+'\n')
    print(json.dumps({'ready_for_material_delivery': result['ready_for_material_delivery'],
                      'pending_count': len(result['missing_or_pending']), 'output': str(args.output),
                      'system_write': False}, ensure_ascii=False))
