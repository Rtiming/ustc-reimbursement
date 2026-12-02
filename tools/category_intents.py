"""从已归属票据与同案候选回执冻结科目计划，全程本地运行。"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import time
import uuid
from collections import defaultdict
from datetime import date
from itertools import combinations
from pathlib import Path

from assistant_contract import APIError
from assistant_files import atomic_json, read_json
from reimbursement_standards import _scope_match, select_rules, validate_profile
from validate_config import money, validate_categories


DATA = Path(__file__).resolve().parents[1] / 'data'
NUMBER = re.compile(r'[0-9]{20}|[0-9]{10}|[0-9]{8}')
GUID = re.compile(r'[A-F0-9]{32}')
SHA = re.compile(r'[a-f0-9]{64}')


class SharedFamilyNeedsAmounts(ValueError):
    pass


def text(value):
    return isinstance(value, str) and bool(value.strip())


def invoice_numbers(value):
    return set(re.findall(r'(?<![0-9])(?:[0-9]{20}|[0-9]{10}|[0-9]{8})(?![0-9])', value or ''))


def csv_rows(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def read_ledgers(service, settings, numbers):
    """只消费案件已登记的台账文件及其固定关联表。"""
    paths = settings.get('ledgers', [])
    if not isinstance(paths, list):
        raise ValueError('category_intent_sources.ledgers须为台账绝对路径列表')
    invoices, matches = {}, []

    def rows(path):
        return csv_rows(service.material_path(str(path)))

    for value in paths:
        path = service.material_path(value)
        if not path.is_file() or path.name not in {'ai_expenses.csv', 'draft_expenses.csv', 'claim_items.csv'}:
            raise ValueError('科目台账须为ai_expenses.csv、draft_expenses.csv或claim_items.csv')
        if path.name == 'draft_expenses.csv':
            invoices_by_pay = defaultdict(set)
            for row in rows(path.with_name('invoice_payments.csv')):
                invoices_by_pay[row['payment_id']].add(row['invoice_no'])
        for row in rows(path):
            declared = (row.get('reimbursement_item') or '').strip()
            if path.name == 'ai_expenses.csv':
                linked = invoice_numbers(row.get('invoice_ref'))
                ids = set((row.get('invoice_ids') or '').split(';')) - {''}
                if ids and path.with_name('invoices.csv').is_file():
                    if path.parent not in invoices:
                        invoices[path.parent] = {r['invoice_id']: r['invoice_no'] for r in rows(path.with_name('invoices.csv'))}
                    linked.update(invoices[path.parent][i] for i in ids if i in invoices[path.parent])
            elif path.name == 'draft_expenses.csv':
                linked = set().union(*(invoices_by_pay[p] for p in (row.get('payment_id') or '').split(';') if p))
            else:
                linked = {row.get('invoice_no')}
            for number in linked & numbers:
                matches.append({'invoice_number': number, 'intent': declared,
                                'description': ' '.join(row.get(k) or '' for k in ('service', 'description', 'item')),
                                'source': f'台账 {path} / {row.get("expense_id") or row.get("claim_id") or number}'})
    return matches


def validate_intent_rows(rows):
    if not isinstance(rows, list):
        raise ValueError('material_context.category_intents须为逐票列表')
    seen = set()
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {'invoice_number', 'intent', 'source'}
                or any(not text(v) for v in row.values()) or not NUMBER.fullmatch(row['invoice_number'])
                or row['invoice_number'] in seen):
            raise ValueError('每张票须登记唯一invoice_number、非空intent及来源source')
        seen.add(row['invoice_number'])


def collect_intents(tickets, ledger, overrides, rules, aliases):
    validate_intent_rows(overrides)
    rules_by_ticket = defaultdict(list)
    ledger_by_ticket = defaultdict(list)
    for row in ledger:
        ledger_by_ticket[row['invoice_number']].append(row)
    by_number = {row['invoice_number']: row for row in overrides}
    for rule in rules:
        keywords = rule.get('match', {}).get('keywords')
        if (not isinstance(keywords, list) or not keywords or not all(map(text, keywords))
                or not text(rule.get('intent')) or not text(rule.get('source'))):
            raise ValueError('owner科目规则须有match.keywords、intent及source')
        for number, ticket in tickets.items():
            descriptions = [ticket.get('native_display_abst', '')] + [r['description'] for r in ledger_by_ticket[number]]
            if any(word.strip().casefold() in (description or '').casefold()
                   for word in keywords for description in descriptions):
                rules_by_ticket[number].append(rule)
    intents, issues = {}, []
    for number in sorted(set(tickets) | set(by_number)):
        if number in by_number:
            chosen = [by_number[number]]
        else:
            chosen = [r for r in ledger_by_ticket[number] if r['intent']] or rules_by_ticket[number]
        subject_sources = defaultdict(list)
        for row in chosen:
            intent = row['intent'].strip()
            subject_sources[aliases.get(intent, intent)].append(row['source'].strip())
        if len(subject_sources) > 1:
            issues.append({'code': 'conflicting_intents', 'invoice_number': number,
                           'reason': '同一张票有多条同级科目声明', 'subjects': dict(subject_sources)})
        elif subject_sources:
            name, sources = next(iter(subject_sources.items()))
            intents[number] = {'subject_name': name, 'source': '；'.join(dict.fromkeys(sources))}
    return intents, issues


def validate_candidate_receipt(data, form):
    if (data.get('ok') is not True or data.get('complete') is not True
            or data.get('action') != 'category-candidates' or data.get('business_transport') != 'native_http'
            or data.get('system_write') is not False or data.get('save_dispatched') is not False
            or any(not text(form.get(k)) or data.get(k) != form[k] for k in ('case_id', 'serial', 'expected_userid'))
            or not isinstance(data.get('groups'), list)):
        raise ValueError('需要同案、同单、同账号的完整category-candidates只读回执')


def acknowledged_claim_amounts(paths, form, tickets):
    """以票面额为基准，只消费同单已核验的逐票实报回执。"""
    amounts = {row['guid']: money(row['amount']) for row in tickets.values()}
    state = read_json(paths['state'])
    for ref in state.get('native_amount_reductions', []):
        path = Path(ref['acknowledgement'])
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != ref['sha256']:
            raise ValueError('实报金额回执SHA变化')
        ack = read_json(path)
        proof = ack['native_amount_readback']
        if (ack['case_id'] != form['case_id'] or ack['serial'] != form['serial']
                or ack['outcome'] != 'saved' or proof.get('independent_http_readback') is not True
                or proof.get('invoice_row_persistence_verified') is not True):
            raise ValueError('逐票实报额须有同单独立回读')
        seen = set()
        for row in proof['rows']:
            ticket = tickets.get(row['invoice_number'], {})
            guid = row['invoice_guid']
            if guid in seen or ticket.get('guid') != guid or money(row['face_amount']) != money(ticket['amount']):
                raise ValueError('逐票实报额与本案票据不符')
            value = money(row['claim_amount'])
            if not 0 <= value <= money(ticket['amount']):
                raise ValueError('逐票实报额超出票面金额范围')
            amounts[guid] = value
            seen.add(guid)
    if sum(amounts.values()) != money(form['amount']):
        raise ValueError('独立回读的逐票实报额与本案净额不闭合')
    return amounts


def split_shared_families(groups, amounts):
    """两条同名同经费分组共享GUID时，要求唯一的整组金额划分。"""
    by_scope = defaultdict(list)
    for current, _, guids in groups:
        by_scope[tuple(guids)].append(current)
    seen = set()
    assignments, evidence = {}, {}
    for guids, rows in by_scope.items():
        if seen.intersection(guids):
            raise ValueError('候选的重复票据范围交叉，无法唯一划分')
        seen.update(guids)
        if len(rows) == 1:
            continue
        pair = {(r['group'], r['project'], r.get('budget')) for r in rows}
        if (len(rows) != 2 or len(pair) != 1 or len(guids) > 16
                or rows[0]['subject'] == rows[1]['subject']):
            raise ValueError('候选返回重叠GUID，不能按同名两组唯一划分')
        total = [money(r['amount'].replace(',', '')) for r in rows]
        if sum(amounts[g] for g in guids) != sum(total):
            raise ValueError('重叠GUID的逐票实报额与两组小计不闭合')
        match = None
        for count in range(1, len(guids)):
            for subset in combinations(guids, count):
                if sum(amounts[g] for g in subset) == total[0]:
                    if match is not None:
                        raise ValueError('重叠GUID有多种金额划分')
                    match = subset
        if match is None:
            raise ValueError('重叠GUID没有符合小计的金额划分')
        sibling = sorted(set(guids).difference(match))
        scope = {rows[0]['group_key']: list(match), rows[1]['group_key']: sibling}
        assignments.update(scope)
        evidence.update({key: scope for key in scope})
    return [(cur, candidates, assignments.get(cur['group_key'], ids))
            for cur, candidates, ids in groups], evidence


def candidate_groups(data, form, tickets, claim_amounts=None):
    groups, scope = [], []
    projects = {r['code'] for r in form.get('funding', [])}
    used = {row['guid']: row for row in tickets.values()}
    for group in data['groups']:
        current, candidates = group['current'], group['candidates']
        if current['project'] not in projects or not isinstance(candidates, list) or not candidates:
            raise ValueError('费用分组的经费与本案不一致或候选为空')
        if any(not text(r.get(k)) for r in candidates for k in ('t.jj_subj', 't.jj_subjname', 't.tk_guids')):
            raise ValueError('原生候选缺少科目或发票GUID')
        selected = [r for r in candidates if r['t.select_flag'] == '已选']
        if (len(selected) != 1 or selected[0]['t.jj_subj'] != current['subject']
                or selected[0]['t.jj_subjname'] != current['subject_name']):
            raise ValueError('回执当前科目与候选已选科目不同')
        guids = sorted(selected[0]['t.tk_guids'].split(','))
        if (len(guids) != len(set(guids)) or not set(guids) <= used.keys()
                or any(sorted(r['t.tk_guids'].split(',')) != guids or r['t.xtype'].split('&')[0] != current['group_key']
                       or money(r['t.amt'].replace(',', '')) != money(current['amount'].replace(',', '')) for r in candidates)):
            raise ValueError('候选与回执的分组、票据或金额不一致')
        scope.extend(guids)
        groups.append((current, candidates, guids))
    if len({g[0]['group_key'] for g in groups}) != len(groups) or set(scope) != set(used):
        raise ValueError('回执分组重复或发票未与本案原件绑定闭合')
    if len(scope) == len(set(scope)):
        return groups, False, {}
    # 旧系统可能每组都返回整单GUID。沿保存门禁只支持金额唯一的一票一组。
    by_amount = {money(row['amount']): guid for guid, row in used.items()}
    amounts = [money(current['amount'].replace(',', '')) for current, _, _ in groups]
    if (len(by_amount) == len(used) == len(groups) and set(amounts) == set(by_amount)
            and all(guids == sorted(used) for _, _, guids in groups)):
        return [(current, candidates, [by_amount[amount]]) for (current, candidates, _), amount in zip(groups, amounts)], True, {}
    if claim_amounts is None:
        raise SharedFamilyNeedsAmounts('候选返回重叠GUID，需要独立回读的逐票实报额')
    resolved, evidence = split_shared_families(groups, claim_amounts)
    return resolved, False, evidence


def read_funding_profiles(service, root):
    root = service.material_path(str(root))
    directory = (root/'profiles').resolve()
    if not directory.is_relative_to(root) or not directory.is_dir():
        raise ValueError('经费规范根目录缺少profiles')
    profiles = []
    for path in sorted(directory.glob('*.json')):
        if not path.resolve().is_relative_to(directory):
            raise ValueError('经费规范路径越界')
        data = path.read_bytes()
        profile = json.loads(data)
        if validate_profile(profile)['issues']:
            raise ValueError('经费规范格式有误：' + path.name)
        profiles.append((profile, hashlib.sha256(data).hexdigest()))
    return profiles


def funding_exclusions(profiles, case_id, project, subject):
    for profile in profiles:
        context = {'case_id': case_id, 'funding_code': project, 'business': subject,
                   'selected_profile_ids': [profile['profile_id']], 'selection_basis': '本单原生费用分组经费'}
        if _scope_match(profile.get('scope', {}), context)[0] is not True:
            continue
        report = select_rules(profile, context, date.today().isoformat())
        for rule in report['applied_rules']:
            effect = rule['effect']
            values = effect['value'] if isinstance(effect['value'], list) else [effect['value']]
            # 兼容存量大研规范的明文枚举。只识别明确的「……不列支」句式。
            explicit = set()
            for match in re.finditer(r'(?:^|[。；])(?:细则明确)?([^，。；]+)不列支(?=[。；]|$)', rule['statement']):
                explicit.update(re.split('[、和及]', match[1]))
            if (subject in explicit or effect['action'] == 'excluded'
                    and (effect['target'] == 'funding.expense_categories' and subject in values
                         or subject in rule['scope'].get('included_business', []))):
                yield {'profile_id': profile['profile_id'], 'rule_id': rule['rule_id'],
                       'statement': rule['statement'], 'source_refs': rule['source_refs']}


def plan_categories(data, form, tickets, intents, profiles, issues, claim_amounts=None):
    result = {'expense_categories': [], 'already_compliant': [], 'issues': list(issues), 'warnings': []}
    validate_candidate_receipt(data, form)
    if not intents:
        return result
    groups, claim_scope, family_scopes = candidate_groups(data, form, tickets, claim_amounts)
    by_guid = {row['guid']: number for number, row in tickets.items()}
    for number in intents.keys() - tickets.keys():
        result['issues'].append({'code': 'invoice_not_bound', 'invoice_number': number,
                                 'reason': '声明的票号未与本单原件和GUID绑定'})
    for current, candidates, guids in groups:
        numbers = [by_guid[guid] for guid in guids]
        declared = {n: intents[n] for n in numbers if n in intents}
        if not declared:
            continue
        targets = {row['subject_name'] for row in declared.values()}
        detail = {'group_key': current['group_key'], 'invoice_numbers': numbers, 'intents': declared}
        for target in sorted(targets):
            for warning in funding_exclusions(profiles, form['case_id'], current['project'], target):
                result['warnings'].append({**warning, **detail, 'code': 'funding_category_excluded',
                                           'reason': '本经费明确排除此科目，需owner决定',
                                           'funding_code': current['project'], 'subject_name': target})
        hits = {target: [row for row in candidates if row['t.jj_subjname'] == target] for target in sorted(targets)}
        for target, rows in hits.items():
            if len(rows) != 1:
                result['issues'].append({**detail, 'code': 'candidate_not_unique',
                                         'reason': '意图无法唯一匹配本组候选',
                                         'subject_name': target, 'candidates': candidates})
        if len(targets) != 1 or (len(declared) != len(numbers) and targets != {current['subject_name']}):
            result['issues'].append({**detail, 'code': 'mixed_group_intents', 'reason': '同组不同科目',
                                     'default_invoice_numbers': [n for n in numbers if n not in declared],
                                     'current_subject_name': current['subject_name']})
            continue
        target = next(iter(targets))
        if len(hits[target]) != 1:
            continue
        candidate, = hits[target]
        if candidate['t.jj_subj'] == current['subject']:
            result['already_compliant'].append({**detail, 'status': '已符合', 'subject_name': target})
        else:
            result['expense_categories'].append({
                'group': current['group'], 'group_key': current['group_key'], 'subject': candidate['t.jj_subj'],
                'subject_name': target, 'amount': current['amount'].replace(',', ''), 'invoice_guids': guids,
                'source': '；'.join(f'{n}：{row["source"]}' for n, row in declared.items()),
                **({'family_scope': family_scopes[current['group_key']]}
                   if current['group_key'] in family_scopes else {}),
            })
    if claim_scope and 0 < len(result['expense_categories']) < len(groups):
        result['issues'].append({'code': 'claim_guid_scope', 'reason': '整单GUID回执的现有保存门禁要求覆盖全部分组',
                                 'group_keys': [g[0]['group_key'] for g in groups]})
    if result['expense_categories'] and (len(form['funding']) != 1 or form.get('funding_policy', {}).get('invoice_level_required')):
        result['issues'].append({'code': 'unsupported_funding_scope',
                                 'reason': '现有stage categories仅支持已绑定单经费且无逐票经费限制'})
    if result['issues'] or result['warnings']:
        result['expense_categories'] = []
    validate_categories(result['expense_categories'])
    return result


def bound_tickets(manifest):
    originals = {r.get('sha256'): r for r in manifest.get('original_files', [])}
    tickets = {}
    for row in manifest.get('selected_invoices', []):
        number, guid, digest = row.get('number', ''), row.get('guid', ''), row.get('source_sha256', '')
        source = originals.get(digest, {})
        if (not NUMBER.fullmatch(number) or not GUID.fullmatch(guid) or not SHA.fullmatch(digest)
                or number in tickets or number not in source.get('invoice_number_candidates', [])):
            raise ValueError('本案已选票缺少唯一票号、GUID或对应的已核原件')
        tickets[number] = row
    if len({row['guid'] for row in tickets.values()}) != len(tickets):
        raise ValueError('本案票号与GUID重复绑定')
    return tickets


def run(service, case_id, action, source_job_id, source_artifact_id, expected_revision, freeze):
    if action != 'plan' or type(freeze) is not bool:
        raise APIError('categories_action', '科目入口仅支持plan及布尔freeze')
    started = last = time.monotonic()
    timings = {}

    def tick(phase):
        nonlocal last
        now = time.monotonic()
        timings[phase] = round(now - last, 6)
        last = now

    _, paths = service.resolve(case_id)
    if service.revision(case_id) != expected_revision:
        raise APIError('revision_conflict', '案件已变化，重新overview后规划科目')
    source, wrapper, request = service._typed_case_artifact(case_id, source_job_id, source_artifact_id,
                                                          'business', ['category-candidates'])
    form = read_json(paths['form'])
    data = wrapper.get('result', {})
    if not form.get('expected_userid'):
        from finance_native_create import checked
        creation = read_json(paths['state']).get('creation_readback')
        if creation:
            bound = checked(creation)
            frozen = checked(bound['input'])
            if (bound.get('case_id') == case_id and frozen.get('case_id') == case_id
                    and bound.get('verification', {}).get('serial') == form['serial']
                    and bound['verification'].get('independent_http_readback') is True):
                form['expected_userid'] = frozen['expected_userid']
    if (source.name != 'output.json' or request.get('execute') is not False or wrapper.get('operation_kind') != 'read'
            or wrapper.get('tab_id') != request['parameters'].get('tab_id')
            or request['parameters'].get('expected_userid') != data.get('expected_userid')):
        raise ValueError('只接受本案原始category-candidates任务回执')
    tick('读取回执')
    context = read_json(paths['case']).get('material_context', {})
    settings = context.get('category_intent_sources', {})
    if not isinstance(settings, dict) or set(settings) - {'ledgers', 'standards_root'}:
        raise ValueError('category_intent_sources只接受ledgers及standards_root')
    manifest = read_json(paths['invoices'])
    rules = read_json(DATA/'category_intent_rules.json')['rules']
    overrides = context.get('category_intents', [])
    selected_numbers = {r.get('number') for r in manifest.get('selected_invoices', [])}
    ledger = read_ledgers(service, settings, selected_numbers)
    # 未声明时无需强制补做旧案缺失的逐票原件绑定。
    tickets = (bound_tickets(manifest) if overrides or rules or any(r['intent'] for r in ledger)
               else {r['number']: r for r in manifest.get('selected_invoices', []) if r.get('number')})
    aliases = read_json(DATA/'category_aliases.json')
    intents, issues = collect_intents(tickets, ledger, overrides, rules, aliases)
    tick('收集科目意图')
    profiles = []
    if intents and settings.get('standards_root'):
        profiles = [profile for profile, _ in read_funding_profiles(service, settings['standards_root'])]
    tick('读取经费规范')
    try:
        result = plan_categories(data, form, tickets, intents, profiles, issues)
    except SharedFamilyNeedsAmounts:
        amounts = acknowledged_claim_amounts(paths, form, tickets)
        result = plan_categories(data, form, tickets, intents, profiles, issues, amounts)
    tick('匹配科目并核经费')
    if service.revision(case_id) != expected_revision:
        raise APIError('revision_conflict', '规划期间案件已变化，重新overview后规划')
    plans = result['expense_categories']
    if plans and freeze:
        change = service.update_case(case_id, 'form', {'expense_categories': plans}, expected_revision)
        result.update(input_receipt=change['input_receipt'], revision=change['revision'])
    tick('冻结本地计划')
    blocked = bool(result['issues'] or result['warnings'])
    receipt = paths['state'].parent/'receipts'/f'category_plan_{uuid.uuid4().hex}.json'
    result.update(ok=not blocked, case_id=case_id, serial=form['serial'], action='plan', system_write=False,
                  business_transport='local', frontend={'state': '未调用财务桥'},
                  frozen=bool(plans and freeze), source={'job_id': source_job_id, 'artifact_id': source_artifact_id,
                  'sha256': hashlib.sha256(source.read_bytes()).hexdigest()},
                  standards_profiles=[p['profile_id'] for p in profiles], receipt=str(receipt),
                  elapsed_seconds=round(time.monotonic() - started, 6), phase_seconds=timings,
                  next='交owner确认科目与范围' if blocked else '沿stage categories保存并回读' if plans and freeze
                  else '确认后冻结本地计划' if plans else '沿用当前科目')
    atomic_json(receipt, result)
    return result
