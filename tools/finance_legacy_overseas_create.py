"""旧系统国际差旅首段草稿、订单恢复和校内转卡结算。"""
import argparse
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from edge_runtime import browser_lock
from finance_access import evaluate, inspect_legacy_overseas, legacy_grid_lookup
from finance_backend import assert_original_transport, mac_native_enabled, transport_identity
from finance_legacy_print_pdf import VISIBLE_CATEGORIES, check_expenses, intended_category
from operator_support import stamp
from assistant_contract import APIError


ROOT = Path(__file__).resolve().parents[1]
ADAPTER = Path(__file__).with_suffix('.js')
FORMAL_PLAN = 'legacy-overseas-plan.json'


def load(path):
    return json.loads(path.read_bytes())


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def freeze(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w', encoding='utf-8') as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())


def money(text):
    if not isinstance(text, str) or not re.fullmatch(r'\d{1,9}\.\d{2}', text):
        raise ValueError('金额须为两位定点小数')
    return int(text.replace('.', ''))


def plain(text, limit, *, empty=False):
    if not isinstance(text, str) or not (0 if empty else 1) <= len(text) <= limit or re.search(r'[#\r\n\x00-\x1f]', text) or '!!!;!!!' in text:
        raise ValueError('文本超出原生参数范围')
    return text


ALLOWANCES = {'伙食补助': '11246', '公杂补助': '11247'}


def approved_allowance(plan, item):
    approval = plan.get('allowance_approval', {})
    category = item.get('category')
    entry = approval.get('rates', {}).get(category, {})
    days = approval.get('approved_days')
    pages = approval.get('pages')
    if (category not in ALLOWANCES or item['form'] != ALLOWANCES[category] or
            approval.get('department') != '国际合作与交流部' or
            item['source'] != plan.get('public_reference') or
            approval.get('source_sha256') != item['source']['sha256'] or
            not isinstance(pages, list) or not pages or not all(type(n) is int and n > 0 for n in pages) or
            type(days) is not int or not 1 <= days <= int(plan.get('days', 0)) or
            item.get('currency') != 'EUR' or entry.get('approved_cny') != item['amount'] or
            money(entry.get('daily_eur')) * days != money(item.get('foreign_amount'))):
        raise ValueError('补贴由职能部门审核，须按同案已核清单、天数和分项金额填报')


def staff_expenses(plan):
    """Verify receipts and separately documented, department-approved allowances."""
    items = plan.get('items')
    if not isinstance(items, list) or not 1 <= len(items) <= 20:
        raise ValueError('老师票据清单为空或过长')
    evidence = set()
    allowances = set()
    for item in items:
        source = item['source']
        path = Path(source['path'])
        if (not path.is_absolute() or path.suffix.lower() not in {'.pdf', '.ofd', '.jpg', '.jpeg', '.png'} or
                digest(path) != source['sha256']):
            raise ValueError('老师票据原件或摘要不匹配')
        category = item.get('category')
        if category in ALLOWANCES:
            approved_allowance(plan, item)
            if category in allowances:
                raise ValueError('同一核准清单的同类补助只能申报一次')
            allowances.add(category)
        else:
            if source['sha256'] in evidence or item['form'] not in {'11244','11245','11246','11249'}:
                raise ValueError('老师票据重复或栏目不匹配')
            evidence.add(source['sha256'])
        expected = money(item['amount'])
        currency = item.get('currency', 'CNY')
        if currency == 'EUR':
            rate = item.get('rate_cny_per_unit', '')
            if item.get('currency') != 'EUR' or not re.fullmatch(r'\d{1,5}(?:\.\d{1,4})?', rate):
                raise ValueError('本案境外交通按来源欧元汇率')
            foreign = money(item['foreign_amount'])
            converted = int((Decimal(foreign) * Decimal(rate)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
            if converted != expected:
                raise ValueError('票面欧元金额和人民币金额不闭合')
        elif currency != 'CNY' or item.get('foreign_amount', item['amount']) != item['amount'] or (
                item.get('rate_cny_per_unit', '1.00') != '1.00'):
            raise ValueError('人民币票据须按原币金额填报，境外币种仅接入已核欧元')
    if allowances != set(plan.get('allowance_approval', {}).get('rates', {})):
        raise ValueError('职能部门清单的补助项目未逐项填齐')
    return items


def validate(plan):
    if any('category' in row for row in plan.get('items', [])):
        forms = {label: number for number, label in VISIBLE_CATEGORIES.items()}
        items = []
        for row in plan['items']:
            if 'category' in row:
                number = forms.get(row['category']) if isinstance(row['category'], str) else None
                if not number or row.get('form', number) != number:
                    raise ValueError('费用类别须与学校填单页的可见栏目一致')
                row = {**row, 'form': number}
            items.append(row)
        plan = {**plan, 'items': items}
    staff = plan.get('schema') == 'ustc-legacy-overseas-staff-first-v1'
    if (not staff and plan.get('schema') != 'ustc-legacy-overseas-initial-v1') or not re.fullmatch(r'[a-z][a-z0-9_-]{1,63}', plan['case_id']):
        raise ValueError('须明确同案国际差旅计划')
    if not re.fullmatch(r'[A-Za-z0-9]{2,40}', plan['expected_userid']) or (not staff and not re.fullmatch(r'\d{8,16}', plan['reference_serial'])):
        raise ValueError('须绑定学校账号及原始单号')
    if staff:
        if plan.get('reference_serial') is not None or plan.get('draft_only') is not True:
            raise ValueError('老师材料核对草稿须单独保存')
        public = plan['public_reference']
        if digest(Path(public['path'])) != public['sha256'] or not plain(plan['approval'], 60):
            raise ValueError('老师公示或任务批件信息发生变化')
        expected = plan['travelers']
        items = staff_expenses(plan)
    else:
        original_path = Path(plan['original_form'])
        if digest(original_path) != plan['original_form_sha256']:
            raise ValueError('原单计划已发生变化')
        original = load(original_path)
        if original['case_id'] != plan['case_id'] or original['serial'] != plan['reference_serial']:
            raise ValueError('参考单号与原案不一致')
        expected = [{'name': row['name'], 'person_id': row['person_id']} for row in original['payments']]
        items = plan['items']
        if (not items or len(items) > 30 or any(row['form'] != '11249' or row.get('currency', 'CNY') != 'CNY' for row in items)):
            raise ValueError('改走旧系统的人民币费用须与原单一致')
        if money(plan['amount']) != money(original['amount']):
            raise ValueError('费用合计偏离原单')
    if plan['travelers'] != expected or len({row['person_id'] for row in expected}) != len(expected) or not 1 <= len(expected) <= 20:
        raise ValueError('填报人员与本案原单不一致')
    if any(not re.fullmatch(r'[A-Za-z0-9]{3,24}', row['person_id']) or
           not re.fullmatch(r'[^/#;!\r\n]{1,30}', row['name']) for row in expected):
        raise ValueError('人员数据无法序列化')
    total = money(plan['amount'])
    if sum(money(row['amount']) for row in items) != total or total <= 0:
        raise ValueError('费用合计偏离原单')
    if plain(plan['duplicate_term'], 35) not in plain(plan['summary'], 80):
        raise ValueError('查重范围未覆盖报销事由')
    plain(plan['description'], 200, empty=True)
    plain(plan['approval'], 60, empty=True)
    days = (date.fromisoformat(plan['end']) - date.fromisoformat(plan['start'])).days + 1
    if not 1 <= days <= 60 or plan['days'] != str(days) or not re.fullmatch(r'\d{1,3}', plan['attachments']):
        raise ValueError('行程或附件张数不匹配')
    if not plan['cities'] or len(set(plan['cities'])) != len(plan['cities']) or any(
        not re.fullmatch(r'[\u3400-\u9fff]{1,30}/[\u3400-\u9fff]{1,30}', city) for city in plan['cities']
    ):
        raise ValueError('须用已核的因公出国目的地选项')
    proc = plan['procedure']
    if not re.fullmatch(r'yb4_zgkjdx_ygcg_save:(?:#\d+-[a-zA-Z0-9_.-]+#;){42}#\d+-[a-zA-Z0-9_.-]+#', proc):
        raise ValueError('首步保存过程不匹配')
    return plan


def check_categories(plan, definition):
    """按用户看到的栏名逐行核对，不能用面板的旧标题推断费用。"""
    forms = [row for row in definition.get('definitions', []) if row.get('func_no') in VISIBLE_CATEGORIES]
    headings = {row['func_no']: row.get('visible_category') for row in forms}
    complete = (definition.get('ok') is True and definition.get('definitions_complete') is True
                and len(forms) == len(headings) == len(VISIBLE_CATEGORIES)
                and set(headings.values()) == set(VISIBLE_CATEGORIES.values()))
    differences = [{'line': n, 'intended': intended_category(row), 'visible': headings.get(row['form']),
                    'amount': row['amount']} for n, row in enumerate(plan['items'], 1)
                   if headings.get(row['form']) != intended_category(row)]
    return {'verified': complete and not differences, 'headings': headings, 'differences': differences,
            'definition_state': definition.get('state')}


def category_changes(prior, plan):
    if (prior.get('schema') != 'ustc-legacy-overseas-staff-first-v1' or prior['description'] or
            {**prior, 'items': None} != {**plan, 'items': None} or len(prior['items']) != len(plan['items'])):
        raise ValueError('类别更正须绑定同案空备注教师单，人员、金额及行程须一致')
    changes = []
    for index, (old, new) in enumerate(zip(prior['items'], plan['items']), 1):
        if ({k:v for k,v in old.items() if k not in {'category','form'}} !=
                {k:v for k,v in new.items() if k not in {'category','form'}}):
            raise ValueError('类别更正不能改动票据、币种、汇率或金额')
        if old['form'] != new['form']:
            if new.get('category') != VISIBLE_CATEGORIES[new['form']]:
                raise ValueError('须指定新栏目的可见名称')
            changes.append({'line': index, 'amount': old['amount'], 'from_form': old['form'],
                            'to_form': new['form'], 'category': new['category']})
        elif old.get('category') != new.get('category'):
            raise ValueError('同一栏位变更名称不能更正学校单据')
    if not changes:
        raise ValueError('未选择需移动的费用')
    return changes


def allowance_changes(prior, plan):
    fixed = set(prior) | set(plan)
    fixed -= {'items', 'amount', 'summary', 'duplicate_term', 'allowance_approval'}
    extras = plan['items'][len(prior['items']):]
    if (prior.get('schema') != 'ustc-legacy-overseas-staff-first-v1' or prior['description'] or
            any(prior.get(key) != plan.get(key) for key in fixed) or prior.get('allowance_approval') or
            prior['items'] != plan['items'][:len(prior['items'])] or not extras or
            any(row.get('category') not in ALLOWANCES for row in extras) or
            money(plan['amount']) != money(prior['amount']) + sum(money(row['amount']) for row in extras)):
        raise ValueError('补助更正须保留原单费用、行程与人员，只增加清单已核补助')
    for row in extras:
        approved_allowance(plan, row)
    return [{'category': row['category'], 'amount': row['amount']} for row in extras]


def student_remark_recipients(plan):
    payments = load(Path(plan['original_form']))['payments']
    if ([{k: row[k] for k in ('person_id', 'name')} for row in payments] != plan['travelers'] or
            any(row['mode'] != 'bank_transfer' or money(row['amount']) <= 0 for row in payments) or
            sum(money(row['amount']) for row in payments) != money(plan['amount'])):
        raise ValueError('学生备注更正须保留原单全部实名转卡金额')
    return [{k: row[k] for k in ('person_id', 'name', 'amount')} for row in payments]


def student_remark_changes(prior, plan, funding_code):
    if (prior['schema'] != 'ustc-legacy-overseas-initial-v1' or
            {**prior, 'description': plan['description']} != plan or not prior['description'] or
            prior['description'] == plan['description'] or
            plan['description'] != '原智能报销单：' + plan['reference_serial']):
        raise ValueError('学生单只允许将原备注改为已绑定的原智能报销单号')
    funding = load(Path(plan['original_form']))['funding']
    if len(funding) != 1 or funding[0]['code'] != funding_code or money(funding[0]['amount']) != money(plan['amount']):
        raise ValueError('学生备注更正须沿用原经费和金额')
    student_remark_recipients(plan)
    return [{'field': 'description', 'value': plan['description']}]


def finish_allowance_edit(args, plan, prior, original, edit, directory, identity):
    stage = args.category_step
    student_remark = getattr(args, 'action', None) == 'student-remark-edit'
    if stage == 'verify':
        previous = legacy_grid_lookup(args.tab_id, plan['expected_userid'], original, 'legacy-order-lookup')
        current = legacy_grid_lookup(args.tab_id, plan['expected_userid'], plan['duplicate_term'], 'legacy-order-lookup')
        bound = readback(args.tab_id, plan, edit)
        rows = current.get('matches', [])
        verified = (previous.get('complete') and previous.get('matches') == [] and current.get('complete')
                    and len(rows) == 1 and rows[0].get('order_id') == edit and rows[0].get('status') == '已提交'
                    and rows[0].get('summary') == plan['summary'] and bound.get('verified') is True
                    and bound.get('bound_order', {}).get('remark_matches_plan') is True)
        if verified and student_remark:
            paid = native_call(args.tab_id, 'legacyOverseasCardStage', plan,
                               {'order_id': edit, 'recipients': student_remark_recipients(plan)}, False)
            verified = (rows[0].get('funding_code') == args.funding_code and
                        paid.get('verified') is True and paid.get('dispatched') is False and
                        paid.get('verified_payee_count') == len(plan['travelers']))
        return {**identity, 'state':'legacy_draft_recovered' if verified else 'legacy_correction_unverified',
                'order_id':edit, 'readback':bound, 'system_write':False, 'verified':bool(verified)}
    if stage.endswith('-next'):
        section = stage.removesuffix('-next')
        path = directory / (section+'-advanced.json')
        if path.exists():
            return {**identity, **load(path), 'system_write':False}
        saved = load(directory / (section+'-reply.json'))
        result = native_call(args.tab_id, 'legacyAdvanceCorrectedOrder', plan, original, edit, section, saved['raw'])
        if result.get('state') == 'legacy_edit_step_advanced':
            freeze(path, result)
        return {**identity, **result, 'system_write':False}
    section, operation = stage.split('-')
    if section == 'payment':
        if student_remark:
            selection = {'recipients': student_remark_recipients(plan)}
        else:
            people = [p for p in plan['travelers'] if p['person_id'] == args.recipient_person_id]
            if len(people) != 1:
                raise ValueError('须指定本案经核对的唯一收款人')
            selection = {**people[0], 'previous_amount':prior['amount']}
    else:
        if not re.fullmatch(r'[A-Za-z0-9]{5,40}', args.funding_code or ''):
            raise ValueError('须指定本案经费号')
        if student_remark:
            paid = native_call(args.tab_id, 'legacyOverseasCardStage', plan,
                               {'order_id': edit, 'recipients': student_remark_recipients(plan)}, False)
            if paid.get('verified') is not True or paid.get('dispatched') is not False:
                raise ValueError('修改稿九人转卡须先独立回读')
        result = legacy_grid_lookup(args.tab_id, plan['expected_userid'], args.funding_code, 'legacy-funding-lookup',
                                    selection_order={'order_id':edit,'amount':plan['amount']})
        rows = [r for r in result.get('matches', []) if r.get('funding_code') == args.funding_code]
        if not result.get('ok') or result.get('match_count') != 1 or len(rows) != 1 or 'selection_id' not in rows[0]:
            raise ValueError('经费未唯一匹配')
        serial = load(directory/'payment-advanced.json')['serial']
        selection = {'funding_code':args.funding_code,'selection_id':rows[0]['selection_id'],'stage_serial':serial}
        if student_remark:
            selection.update(project_name=rows[0]['name'], notice=rows[0]['notice'])
    inputs = {**identity, 'order_id':edit, 'step':section, 'selection':selection}
    params = [plan, original, edit, section, selection]
    if operation == 'save':
        preview = load(args.prepared) if args.prepared else {}
        if (any(preview.get(k) != v for k,v in inputs.items()) or
                preview.get('state') != 'legacy_edit_step_prepared' or
                not re.fullmatch(r'[a-f0-9]{64}', preview.get('fingerprint',''))):
            raise ValueError('请使用本次结算或经费预检回执')
        freeze(directory/(section+'-intent.json'), {**inputs,'preview_sha256':digest(args.prepared)})
        params.append(preview['fingerprint'])
    result = native_call(args.tab_id, 'legacyContinueRemarkEdit', *params)
    if operation == 'save':
        freeze(directory/(section+'-reply.json'), result)
        raw = result.pop('raw', None)
        if not isinstance(raw,str) or not raw.startswith('passlocal('):
            result['state'] = 'legacy_correction_step_requires_lookup'
    return {**inputs, **result, 'system_write':None if operation == 'save' else False}


def category_edit_step(args, plan, binding, original, prior, changes):
    """逐步接续学校修改订单。建修改稿和保存费用各自持有唯一原意图。"""
    stage = args.category_step
    student_remark = args.action == 'student-remark-edit'
    adapter = 'legacyAppendApprovedAllowances' if args.action == 'allowance-edit' else 'legacyReclassifyExpenses'
    directory = (ROOT / '.local' / 'legacy-draft-intents' / plan['case_id'] / (args.action+'-'+original))
    directory.mkdir(parents=True, exist_ok=True)
    identity = {k:binding[k] for k in ('plan_sha256','tab_id','browser_transport')}
    identity.update(case_id=plan['case_id'], original_id=original, prior_sha256=digest(args.amend_prior_plan))
    if stage == 'open':
        lookup = legacy_grid_lookup(args.tab_id, plan['expected_userid'], original, 'legacy-order-lookup')
        rows = lookup.get('matches', [])
        if (not lookup.get('complete') or len(rows)!=1 or rows[0]['order_id']!=original or
                rows[0]['status']!='已提交' or rows[0]['summary']!=prior['summary'] or
                Decimal(rows[0]['amount'].replace(',',''))!=Decimal(prior['amount'])):
            raise ValueError('须唯一核对本人本案原单号、状态和金额')
        if student_remark:
            if rows[0].get('funding_code') != args.funding_code:
                raise ValueError('原订单经费与本案不符')
            paid = native_call(args.tab_id, 'legacyOverseasCardStage', prior,
                               {'order_id': original, 'recipients': student_remark_recipients(plan)}, False)
            if paid.get('verified') is not True or paid.get('dispatched') is not False:
                raise ValueError('修改前须独立核对原单九人转卡')
        freeze(directory/'open-intent.json', identity)
        result = native_call(args.tab_id,'legacyOpenRemarkCorrection',prior,original,not student_remark)
        freeze(directory/'open-reply.json', result)
        if result.get('state')!='legacy_modify_open_reply':
            return {**identity,'state':result.get('state'),'changes':changes,'system_write':None}
    if load(directory/'open-intent.json') != identity:
        raise ValueError('请使用原案修改意图的计划、账号和通道')
    reply = load(directory/'open-reply.json').get('reply') or ''
    match = re.search(r';c_order_id:(\d+);c_serial_no:\1;o_serial_no:(\d+);o_order_id:\2;', reply)
    if not reply.startswith('passlocal(') or not match or match[1]!=original or match[2]==original:
        return {**identity,'state':'legacy_category_edit_id_unverified','system_write':None}
    edit = match[2]
    if stage == 'open':
        return {**identity,'order_id':edit,'state':'legacy_modify_open_reply','changes':changes,'system_write':True}
    if stage not in {'open','resume','stage','preview','save'}:
        if args.action not in {'allowance-edit','student-remark-edit'}:
            raise ValueError('该步骤须使用有完整结算回读的更正流程')
        return finish_allowance_edit(args,plan,prior,original,edit,directory,identity)
    if stage == 'resume':
        result = native_call(args.tab_id,'legacyResumeRemarkEditor',prior,original,edit,reply)
    elif stage == 'save':
        preview = load(args.prepared) if args.prepared else {}
        if (any(preview.get(k)!=v for k,v in {**identity,'order_id':edit}.items()) or
                preview.get('state')!='legacy_edit_ready' or not re.fullmatch(r'[0-9a-f]{64}',preview.get('fingerprint',''))):
            raise ValueError('须使用本次类别更正的费用预检回执')
        freeze(directory/'expenses-intent.json',{**identity,'edit_id':edit,'preview_sha256':digest(args.prepared)})
        if student_remark:
            result = native_call(args.tab_id,'legacySaveStudentReferenceRemark',plan,original,edit,
                                 prior['description'],preview['fingerprint'])
        else:
            result = native_call(args.tab_id,adapter,prior,plan,original,edit,stage,preview['fingerprint'])
        freeze(directory/'expenses-reply.json', result)
        raw = result.pop('raw', '') or ''
        if (result.get('state')=='legacy_edit_expenses_reply' and
                (not raw.startswith('passlocal(') or not re.search(r';bx_order_id:'+re.escape(edit)+r'\s*[;)]',raw))):
            result['state'] = 'legacy_category_save_requires_lookup'
    elif student_remark:
        if stage != 'preview':
            raise ValueError('备注更正只预检原费用，不修改科目')
        result = native_call(args.tab_id,'legacySaveStudentReferenceRemark',plan,original,edit,prior['description'])
    else:
        result = native_call(args.tab_id,adapter,prior,plan,original,edit,stage)
    return {**identity,**result,'order_id':edit,'changes':changes,'system_write':None if stage=='save' else False}


def intent_paths(case_id, serial):
    if not re.fullmatch(r'[a-z][a-z0-9_-]{1,63}', case_id) or (serial is not None and not re.fullmatch(r'\d{8,16}', serial)):
        raise ValueError('旧报账原意图须绑定合法案件及原单号')
    folder = ROOT / '.local' / 'legacy-draft-intents' / case_id
    key = serial or 'first-staff-draft'
    return folder / (key + '.json'), folder / (key + '.plan.json')


def replacement_paths(pending, retained_plan, plan_path, receipt_path):
    """原保存未返回编号，经办人明确另建一单后，分别保留两次请求。"""
    original, receipt, plan = load(pending), load(receipt_path), load(plan_path)
    if (plan.get('schema') != 'ustc-legacy-overseas-initial-v1' or not plan.get('reference_serial') or
            original.get('state') != 'legacy_draft_intent' or original.get('no_replay') is not True or
            not (digest(plan_path) == digest(retained_plan) == original.get('plan_sha256') == receipt.get('plan_sha256')) or
            receipt.get('case_id') != plan['case_id'] or receipt.get('reference_serial') != plan['reference_serial'] or
            receipt.get('state') != 'legacy_draft_write_requires_lookup' or receipt.get('dispatched') is not True or
            receipt.get('tab_id') != original.get('tab_id') or receipt.get('browser_transport') != original.get('browser_transport') or
            receipt.get('order_id') or receipt.get('readback', {}).get('verified') is not False):
        raise ValueError('另建须绑定原案、原未定保存回执及未变的人员和金额')
    stem = pending.stem + '-replacement-1'
    return pending.with_name(stem + '.json'), pending.with_name(stem + '.plan.json')


def native_call(tab, name, *arguments):
    if name not in {'legacyOverseasCreate', 'legacyOverseasCheckPayees', 'legacyOverseasReadBoundOrder',
                    'legacyOverseasCardStage', 'legacyOverseasRestoreReply', 'legacyOverseasPrintReadiness',
                    'legacyOverseasPrintContent', 'legacyOverseasFundingStage', 'legacyOpenRemarkCorrection',
                    'legacyResumeRemarkEditor', 'legacySaveBlankRemark', 'legacySaveStudentReferenceRemark',
                    'legacyContinueRemarkEdit',
                    'legacyReclassifyExpenses', 'legacyAppendApprovedAllowances', 'legacyAdvanceCorrectedOrder'}:
        raise ValueError('未知旧报账原生动作')
    values = ','.join(json.dumps(value, ensure_ascii=False) for value in arguments)
    source = '(async()=>{' + ADAPTER.read_text() + ';return ' + name + '(' + values + ');})()'
    return evaluate(tab, source)


def print_order_id(plan, plan_sha, first):
    if first is None:
        raise ValueError('打印正文须引用同案首段订单回执')
    receipt = load(first)
    bound = receipt.get('readback', {}).get('bound_order', {})
    order = receipt.get('order_id')
    if (receipt.get('case_id') != plan['case_id'] or receipt.get('plan_sha256') != plan_sha or
            receipt.get('state') not in {'legacy_draft_order_returned', 'legacy_draft_recovered'} or
            receipt.get('readback', {}).get('verified') is not True or
            not isinstance(order, str) or not re.fullmatch(r'[1-9]\d{0,31}', order) or
            bound.get('state') != 'legacy_bound_order_verified' or bound.get('order_id') != order or
            bound.get('summary') != plan['summary'] or bound.get('amount') != plan['amount']):
        raise ValueError('打印须有同案订单编号、摘要及金额的独立回读')
    return order


def card_stage_input(plan, binding, first, payer_id):
    staff = plan.get('schema') == 'ustc-legacy-overseas-staff-first-v1'
    if not first or not (staff or plan.get('schema') == 'ustc-legacy-overseas-initial-v1'):
        raise ValueError('结算须引用已验证的本案国际差旅草稿')
    initial = load(first)
    if (initial.get('plan_sha256') != binding['plan_sha256'] or initial.get('tab_id') != binding['tab_id'] or
            initial.get('browser_transport') != binding['browser_transport'] or
            initial.get('case_id') != plan['case_id'] or initial.get('state') not in {
                'legacy_draft_order_returned', 'legacy_draft_recovered'} or not initial.get('readback', {}).get('verified')):
        raise ValueError('银行卡阶段须引用本案同账号、同标签及已回读的原订单')
    id_value = initial.get('order_id')
    if not isinstance(id_value, str) or not re.fullmatch(r'[1-9]\d{0,31}', id_value):
        raise ValueError('缺少同案原订单编号')
    if staff:
        rows = [row for row in plan['travelers'] if row['person_id'] == payer_id]
        if len(rows) != 1:
            raise ValueError('指定收款人须为本案已核出差人')
        settlement = {'recipient': rows[0]}
    else:
        original_form = Path(plan['original_form'])
        if payer_id or digest(original_form) != plan['original_form_sha256']:
            raise ValueError('学生转卡须逐人沿用冻结原单')
        payments = load(original_form)['payments']
        if ([(p['person_id'], p['name']) for p in payments] != [(p['person_id'], p['name']) for p in plan['travelers']]
                or sum(money(p['amount']) for p in payments) != money(plan['amount'])
                or any(p.get('mode') != 'bank_transfer' or money(p['amount']) <= 0 for p in payments)):
            raise ValueError('原单收款人或金额不匹配')
        settlement = {'recipients': [{k: p[k] for k in ('person_id', 'name', 'amount')} for p in payments]}
    original = first.with_suffix('.private-reply.json')
    reply = load(original).get('raw')
    if not isinstance(reply, str) or len(reply) > 50000:
        raise ValueError('缺少原始首段回执')
    variables = re.findall(r'(?:local\(|;)\s*([a-zA-Z0-9_-]+):([^;)]*)', reply)
    keys = {'bx_order_id','bx_jump_flag','bx_datas','bx_count','bx_amt','bx_wtamt','bx_ytamt'}
    selected = [(key.lower(), value) for key, value in variables if key.lower() in keys]
    if len(selected) != len(keys) or set(key for key, _ in selected) != keys:
        raise ValueError('原首段回执身份或金额字段不完整')
    collected = {key: value if key == 'bx_datas' else value.strip() for key, value in selected}
    if collected['bx_order_id'] != id_value or collected['bx_jump_flag'] != 'true' or not re.match(
            r'^(?:pass|success)local\(', reply.lstrip(), re.IGNORECASE):
        raise ValueError('原回执尚未进入结算阶段')
    return {'order_id': id_value, **settlement, 'previous': collected}, digest(original)


def readback(tab, plan, order_id=None):
    try:
        found = legacy_grid_lookup(tab, plan['expected_userid'], order_id or plan['duplicate_term'], 'legacy-order-lookup')
    except (RuntimeError, OSError):
        found = {}
    matches = [row for row in found.get('matches', []) if (order_id is None or row['order_id'] == order_id) and
               row['summary'] == plan['summary'] and
               re.fullmatch(r'\d+(?:\.\d{1,2})?', row['amount'].replace(',', '')) and
               Decimal(row['amount'].replace(',', '')) * 100 == money(plan['amount'])]
    result = {'query_ok': found.get('ok') is True, 'scope': found.get('scope'), 'verified': False, 'matches': matches}
    candidate = order_id or (matches[0]['order_id'] if len(matches) == 1 else None)
    if isinstance(candidate, str) and re.fullmatch(r'[1-9]\d{0,31}', candidate):
        try:
            by_id = native_call(tab, 'legacyOverseasReadBoundOrder', plan, candidate)
        except (RuntimeError, OSError):
            by_id = {'state': 'legacy_bound_order_read_failed', 'ok': False}
        result.update(bound_order=by_id, verified=by_id.get('state') == 'legacy_bound_order_verified')
    return result


def prepare_settlement(tab, plan):
    original = load(Path(plan['original_form']))
    payments, sources = original['payments'], original.get('funding', [])
    total = money(plan['amount'])
    if (not all(row.get('mode') == 'bank_transfer' and money(row['amount']) > 0 for row in payments) or
            sum(money(row['amount']) for row in payments) != total or len(sources) != 1 or
            money(sources[0]['amount']) != total or not re.fullmatch(r'[A-Z0-9]{4,24}', sources[0]['code'])):
        return {'state': 'legacy_settlement_source_mismatch', 'ok': False}
    people = native_call(tab, 'legacyOverseasCheckPayees', plan)
    if people.get('state') != 'legacy_payees_checked':
        return people
    checks = people.get('checks', [])
    if [row.get('name') for row in checks] != [row['name'] for row in payments]:
        return {'state': 'legacy_settlement_payee_order_changed', 'ok': False}
    entries = [{'name': pay['name'], 'amount': pay['amount'], 'school_card_verified': check.get('eligible') is True}
               for pay, check in zip(payments, checks)]
    funding = legacy_grid_lookup(tab, plan['expected_userid'], sources[0]['code'], 'legacy-funding-lookup')
    if not funding.get('ok'):
        return funding
    closed = all(row['school_card_verified'] for row in entries) and funding.get('found') is True
    return {'state': 'legacy_settlement_inputs_checked', 'ok': True, 'verified_inputs': closed,
            'overall_amount': plan['amount'], 'payments': entries, 'funding': funding.get('matches', [])}


def recovered_browser_response(tab, plan, marker):
    if not isinstance(marker, str) or not re.fullmatch(r'[a-f0-9]{32}', marker):
        return None
    return native_call(tab, 'legacyOverseasRestoreReply', plan['expected_userid'], marker)


def _pin_plan(path, content):
    try:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError:
        if path.read_bytes() != content:
            raise ValueError('原旧报账填报计划已冻结')


def _initial_procedure():
    base = ['11261-ygcgdtl.chr_sum', '11261-ygcgdtl.bx_group_id', '10005-order_id', '10005-order_bxl_paga',
            '11242-yyb.ygcg_startdate', '11242-yyb.ygcg_pzwh', '11242-yyb.ygcg_fj', '11242-yyb.ygcg_enddate',
            '11242-yyb.ygcg_days', '11242-yyb.ygcg_chr_describe', '11242-yyb.ygcg_chager_name',
            '11242-yyb.ygcg_ccgj', '11242-yyb.ygcg_bxsy', '11242-yyb.invoice_remark',
            '11242-yyb.invoice_authed', '11242-yyb.bx_id']
    for number, slot in zip(('11244', '11245', '11246', '11247', '11249'), range(1, 6)):
        base.extend([f'{number}-ygcgdtl.ygcg_fee_{slot}_wh', f'{number}-ygcgdtl.ygcg_fee_{slot}',
                     f'{number}-ygcgdtl.money_type', f'{number}-ygcgdtl.money_rate', f'{number}-MULTICOUNT'])
    base.extend(['0-userinfo.username', '0-userinfo.userid'])
    return 'yb4_zgkjdx_ygcg_save:' + ';'.join(f'#{key}#' for key in base)


def command(service, request, folder):
    """Bind the official task to its case, school account and same-case receipt."""
    actions = {
        'legacy-overseas-prepare': 'prepare',
        'legacy-overseas-create': 'create',
        'legacy-overseas-payees': 'payees',
        'legacy-overseas-settlement-prepare': 'settlement-prepare',
        'legacy-overseas-recover': 'recover',
    }
    p = request['parameters']
    action = actions[p['action']]
    case_id = request['case_id']
    expected_userid, tab = p.get('expected_userid'), p.get('tab_id')
    keys = {'action', 'tab_id', 'expected_userid'}
    if action == 'prepare':
        keys.add('plan')
    elif action == 'create':
        keys.update({'job_id', 'artifact_id'})
    if request['execute'] != (action == 'create') or set(p) != keys or not isinstance(tab, str) or not re.fullmatch(r'\d+', tab) or (
        not isinstance(expected_userid, str) or not re.fullmatch(r'[A-Za-z0-9]{2,40}', expected_userid)
    ):
        raise APIError('legacy_overseas_scope', '旧报账任务须明确同案、账号及标签')
    _, paths = service.resolve(case_id)
    original_path = paths['form']
    original = load(original_path)
    serial = original.get('serial')
    if not isinstance(serial, str) or not re.fullmatch(r'\d{8,16}', serial):
        raise APIError('legacy_overseas_source', '须绑定本案已登记的原始单号')
    pending, retained_plan = intent_paths(case_id, serial)
    argv = [service.python, str(Path(__file__)), action, '--tab-id', tab,
            '--output', str(folder / 'output.json')]
    if action == 'prepare':
        details = p['plan']
        accept = {'duplicate_term', 'summary', 'description', 'start', 'end', 'days', 'approval', 'cities', 'attachments', 'items'}
        if not isinstance(details, dict) or set(details) not in (accept, accept - {'description'}):
            raise APIError('legacy_overseas_plan', '仅接受出行、事由、附件及费用明细')
        plan = validate({'description': '', **details, 'schema': 'ustc-legacy-overseas-initial-v1', 'expected_userid': expected_userid,
            'case_id': case_id, 'reference_serial': serial, 'amount': original['amount'],
            'original_form': str(original_path), 'original_form_sha256': digest(original_path),
            'travelers': [{'name': row['name'], 'person_id': row['person_id']} for row in original['payments']],
            'procedure': _initial_procedure()})
        plan_path = folder / FORMAL_PLAN
        _pin_plan(plan_path, (json.dumps(plan, ensure_ascii=False, indent=2) + '\n').encode())
    elif action == 'create':
        if pending.exists():
            raise APIError('legacy_overseas_original_pending', '旧报账已有原保存意图，请走原请求恢复')
        prep, result, previous = service._typed_case_artifact(
            case_id, p['job_id'], p['artifact_id'], 'access', ['legacy-overseas-prepare'])
        if result.get('state') != 'legacy_draft_prepared' or result.get('dispatched') is not False or (
            previous['parameters'].get('tab_id') != tab or previous['parameters'].get('expected_userid') != expected_userid
        ):
            raise APIError('legacy_overseas_preflight', '须用同标签同账号的已通过预检回执')
        plan_path = service.job_folder(case_id, p['job_id']) / FORMAL_PLAN
        if digest(plan_path) != result.get('plan_sha256'):
            raise APIError('legacy_overseas_preflight', '冻结计划或预检回执已变')
        argv.extend(['--prepared', str(prep)])
    else:
        if not pending.is_file() or not retained_plan.is_file() or digest(retained_plan) != load(pending).get('plan_sha256'):
            raise APIError('legacy_overseas_recovery_source', '未找到同案原意图及其冻结计划')
        plan_path = retained_plan
    plan = validate(load(plan_path))
    if plan['case_id'] != case_id or plan['expected_userid'] != expected_userid or Path(plan['original_form']) != original_path:
        raise APIError('legacy_overseas_scope', '旧报账冻结计划与本案账号或原单不同')
    return [*argv, '--plan', str(plan_path)]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('action', choices=['category-preview','category-edit','allowance-edit','student-remark-edit','prepare', 'create', 'recover', 'payees', 'case-teacher-payee',
                                       'settlement-prepare', 'card-stage-prepare', 'card-stage-save', 'card-stage-recover',
                                       'print-stage-check', 'print-content-check','funding-prepare','funding-save','funding-recover'])
    ap.add_argument('--tab-id', required=True)
    ap.add_argument('--plan', type=Path, required=True)
    ap.add_argument('--output', type=Path, required=True)
    ap.add_argument('--prepared', type=Path)
    ap.add_argument('--first-receipt', type=Path)
    ap.add_argument('--settlement-receipt', type=Path)
    ap.add_argument('--amend-first-receipt', type=Path)
    ap.add_argument('--amend-prior-plan', type=Path)
    ap.add_argument('--category-step', choices=['open','resume','stage','preview','save','expenses-next',
                    'payment-preview','payment-save','payment-next','funding-preview','funding-save','funding-next','verify'])
    ap.add_argument('--funding-code')
    ap.add_argument('--authorized-replacement-of', type=Path,
                    help='仅在经办人明确要求保留原未知记录且另建一张时，引用原保存回执')
    ap.add_argument('--recipient-person-id')
    args = ap.parse_args()
    if not mac_native_enabled() or not re.fullmatch(r'\d+', args.tab_id) or args.output.exists():
        raise ValueError('须指定已核Mac工作页和全新回执路径')
    plan = validate(load(args.plan))
    pending, retained_plan = intent_paths(plan['case_id'], plan['reference_serial'])
    replacement = {}
    amend = None
    if args.action in {'category-edit','allowance-edit','student-remark-edit'}:
        if not (args.category_step and args.amend_first_receipt and args.amend_prior_plan) or args.authorized_replacement_of:
            raise ValueError('类别更正须提供原计划、原首段回执及办理步骤')
        prior = validate(load(args.amend_prior_plan))
        if args.action == 'student-remark-edit':
            if args.recipient_person_id:
                raise ValueError('学生单备注更正须保持全体收款人')
            changes = student_remark_changes(prior, plan, args.funding_code)
        else:
            changes = allowance_changes(prior, plan) if args.action == 'allowance-edit' else category_changes(prior, plan)
        original = print_order_id(prior, digest(args.amend_prior_plan), args.amend_first_receipt)
    elif args.amend_first_receipt or args.amend_prior_plan:
        if not (args.amend_first_receipt and args.amend_prior_plan) or args.authorized_replacement_of:
            raise ValueError('同单补录须同时引用原计划和原单回执')
        prior = validate(load(args.amend_prior_plan))
        if (prior.get('schema') != 'ustc-legacy-overseas-staff-first-v1' or
                any(plan.get(k) != prior.get(k) for k in ('schema','case_id','expected_userid','travelers',
                                                          'start','end','approval','public_reference','cities','days')) or
                plan['items'][:len(prior['items'])] != prior['items'] or money(plan['amount']) <= money(prior['amount']) or
                digest(retained_plan) != digest(args.amend_prior_plan)):
            raise ValueError('补录须沿用本案原人员、行程和已有费用')
        order = print_order_id(prior, digest(args.amend_prior_plan), args.amend_first_receipt)
        previous, _ = card_stage_input(prior, load(args.amend_first_receipt), args.amend_first_receipt,
                                       prior['travelers'][0]['person_id'])
        record_id = previous['previous']['bx_datas'].strip()
        if not re.fullmatch(r'[1-9]\d{0,31}', record_id):
            raise ValueError('补录须唯一原费用记录')
        amend = {'order_id': order, 'plan': prior, 'expense_record_id': record_id}
        pending = pending.with_name(pending.stem+'-amend-'+order+'.json')
        retained_plan = pending.with_suffix('.plan.json')
        replacement = {'amended_order_id': order, 'previous_plan_sha256':digest(args.amend_prior_plan)}
    if args.authorized_replacement_of:
        replacement = {'replaces_unknown_receipt_sha256': digest(args.authorized_replacement_of),
                       'previous_intent_sha256': digest(pending), 'previous_request_preserved': True}
        pending, retained_plan = replacement_paths(pending, retained_plan, args.plan, args.authorized_replacement_of)
    binding = {'plan_sha256': digest(args.plan), 'adapter_sha256': digest(ADAPTER),
               'tab_id': args.tab_id, 'browser_transport': transport_identity()}
    def same_job(source, *, recovery=False):
        if any(source.get(k) != v for k, v in binding.items() if not (recovery and k == 'adapter_sha256')):
            raise ValueError('原任务浏览器或冻结输入不一致')
    with browser_lock():
        check_form = args.action in {'category-preview','category-edit','prepare','create','card-stage-prepare',
                                     'card-stage-save','funding-prepare','funding-save'}
        if check_form or (args.action in {'allowance-edit','student-remark-edit'} and args.category_step in {'open','resume','stage','preview','save'}):
            audit = check_categories(plan, inspect_legacy_overseas(args.tab_id, plan['expected_userid']))
            if args.action == 'category-preview' or not audit['verified']:
                result = {**binding, 'case_id': plan['case_id'], 'observed_at': stamp(), 'system_write': False,
                          'dispatched': False, 'state': 'legacy_categories_verified' if audit['verified']
                          else 'legacy_category_mismatch', 'category_check': audit}
                freeze(args.output, result)
                print(json.dumps(result, ensure_ascii=False))
                return 0 if audit['verified'] else 2
        if args.action in {'category-edit','allowance-edit','student-remark-edit'}:
            result = category_edit_step(args, plan, binding, original, prior, changes)
            freeze(args.output, {**binding,**result,'observed_at':stamp()})
            print(json.dumps(result,ensure_ascii=False))
            return 0 if result['state'] in {'legacy_modify_open_reply','legacy_edit_form_opening',
                                           'legacy_edit_ready','legacy_edit_expenses_reply','legacy_edit_step_advanced',
                                           'legacy_edit_step_prepared','legacy_edit_step_reply','legacy_draft_recovered'} else 2
        if args.action == 'recover':
            intent = load(pending)
            assert_original_transport(intent)
            same_job(intent, recovery=True)
            retained = recovered_browser_response(args.tab_id, plan, intent.get('marker'))
            raw = (retained or {}).pop('raw_first_stage_reply', None)
            if isinstance(raw, str):
                freeze(args.output.with_suffix('.private-reply.json'), {'raw': raw})
            original_response = (retained or {}).get('response') or {}
            order_id = original_response.get('order_id') if original_response.get('accepted') is True else None
            status = readback(args.tab_id, plan, order_id)
            record = {**binding, 'state': 'legacy_draft_recovered', 'readback': status, 'request_replayed': False,
                      'order_id': order_id, 'recovered_browser_response': retained}
        elif args.action == 'settlement-prepare':
            record = {**binding, **prepare_settlement(args.tab_id, plan)}
        elif args.action == 'funding-recover':
            order = print_order_id(plan, binding['plan_sha256'], args.first_receipt)
            original = load(pending.parent/('funding-'+order+'.json'))
            if (original.get('case_id') != plan['case_id'] or original.get('order_id') != order or
                    original.get('plan_sha256') != binding['plan_sha256'] or original.get('no_replay') is not True):
                raise ValueError('缺少同案原选经费意图')
            index=legacy_grid_lookup(args.tab_id,plan['expected_userid'],order,'legacy-order-lookup')
            rows=[x for x in index.get('matches',[]) if x['order_id']==order and x['summary']==plan['summary'] and
                  x['funding_code']==original['funding_code'] and Decimal(x['amount'].replace(',',''))==Decimal(plan['amount'])]
            verified=index.get('complete') is True and len(rows)==1
            record={**binding,'state':'legacy_funding_verified' if verified else 'legacy_funding_still_unknown',
                    'verified':verified,'matches':rows,'order_id':order,'request_replayed':False}
        elif args.action in {'funding-prepare','funding-save'}:
            stage, original_sha = card_stage_input(plan,binding,args.first_receipt,args.recipient_person_id)
            if not args.settlement_receipt:
                raise ValueError('选经费须有同单结算回执')
            card = load(args.settlement_receipt)
            if (any(card.get(k) != binding[k] for k in ('plan_sha256','tab_id','browser_transport')) or
                    card.get('case_id') != plan['case_id'] or card.get('order_id') != stage['order_id'] or
                    card.get('original_first_reply_sha256') != original_sha or card.get('accepted') is not True or
                    card.get('flag') is not True or card.get('response_order_id') != stage['order_id'] or
                    card.get('dispatched') is not True or card.get('amount') != plan['amount']):
                raise ValueError('同单结算步骤未进入选项目')
            replyfile=args.settlement_receipt.with_suffix('.private-reply.json')
            if replyfile.is_file():
                raw=load(replyfile)['raw']
                serials=re.findall(r'(?:local\(|;)\s*order_serial_no:([^;)]*)',raw,re.I)
                if len(serials)!=1 or not re.fullmatch(r'(?:[1-9]\d{0,31})?',serials[0].strip()):
                    raise ValueError('预约号原值不唯一')
                stage['serial']=serials[0].strip()
            else:
                # 早期结算回执单独保存已解析的预约号和原字段名。只接续本次明确另建、
                # 已按新号核过的订单。首次选项目之前学校可以尚未分配预约号。
                new=load(args.first_receipt)
                old_serial=card.get('next_stage_serial')
                if (not args.authorized_replacement_of or new.get('amended_order_id') or
                        not new.get('previous_request_preserved') or new.get('order_id')!=stage['order_id'] or
                        new.get('replaces_unknown_receipt_sha256')!=digest(args.authorized_replacement_of) or
                        card.get('replaces_unknown_receipt_sha256')!=new.get('replaces_unknown_receipt_sha256') or
                        'next_stage_serial' not in card or card.get('response_field_names',[]).count('order_serial_no')!=1 or
                        old_serial is not None and not re.fullmatch(r'[1-9]\d{0,31}',old_serial)):
                    raise ValueError('缺少可确认的同单结算预约号')
                index=legacy_grid_lookup(args.tab_id,plan['expected_userid'],stage['order_id'],'legacy-order-lookup')
                if index.get('complete') is not True or index.get('matches')!=[] or (pending.parent/('funding-'+stage['order_id']+'.json')).exists():
                    raise ValueError('本单已进入订单列表、有在途经费请求或查询不完整；只回读原单')
                stage['serial']=old_serial or ''
            form=load(ROOT/'cases'/plan['case_id']/'form.json')
            funds=form['funding']
            if len(funds)!=1 or money(funds[0]['amount'])!=money(plan['amount']):
                raise ValueError('本次选经费仅处理同案单项目足额分配')
            query=legacy_grid_lookup(args.tab_id,plan['expected_userid'],funds[0]['code'],'legacy-funding-lookup',
                                     selection_order={'order_id':stage['order_id'],'amount':plan['amount']})
            if not query.get('found') or query.get('match_count')!=1:
                raise ValueError('学校未为本次订单返回唯一经费项目')
            stage['project']=query['matches'][0]
            proof={**binding,'order_id':stage['order_id'],'funding_code':funds[0]['code'],
                   'card_receipt_sha256':digest(args.settlement_receipt),'case_id':plan['case_id']}
            write=args.action=='funding-save'
            if write:
                preview=load(args.prepared) if args.prepared else {}
                if preview.get('state')!='legacy_funding_prepared' or any(preview.get(k)!=v for k,v in proof.items()):
                    raise ValueError('须引用相同订单和项目的选经费预检')
                stage.update(marker=uuid.uuid4().hex,prepared=preview['fingerprint'])
                freeze(pending.parent/('funding-'+stage['order_id']+'.json'),{**proof,'marker':stage['marker'],'no_replay':True})
            result=native_call(args.tab_id,'legacyOverseasFundingStage',plan,stage,write)
            reply=result.pop('raw_funding_reply',None)
            if isinstance(reply,str):
                freeze(args.output.with_suffix('.private-reply.json'),{'raw':reply})
            record={**proof,**result}
            if write and result.get('dispatched') is True:
                lookup=legacy_grid_lookup(args.tab_id,plan['expected_userid'],stage['order_id'],'legacy-order-lookup')
                matches=[row for row in lookup.get('matches',[]) if row['order_id']==stage['order_id'] and
                         row['funding_code']==funds[0]['code'] and row['summary']==plan['summary'] and
                         Decimal(row['amount'].replace(',',''))==Decimal(plan['amount'])]
                record.update(verified=lookup.get('ok') is True and len(matches)==1,matches=matches)
        elif args.action == 'print-content-check':
            order = print_order_id(plan, binding['plan_sha256'], args.first_receipt)
            result = native_call(args.tab_id, 'legacyOverseasPrintContent', plan, order, True)
            content = result.pop('html', None)
            styles = result.pop('school_print_styles', None)
            if result.get('state') == 'legacy_print_content_returned' and content:
                private = args.output.with_suffix('.private-content.json')
                result['expense_check'] = check_expenses(content, plan['items'])
                freeze(private, {'html':content,'school_print_styles':styles,'order_id':order,
                                 'expense_check':result['expense_check'],
                                 'school_barcode_verified':result.get('school_barcode_verified') is True})
                result['content_sha256'] = digest(private)
                if not result['expense_check']['verified']:
                    result['state'] = 'legacy_print_content_requires_review'
            record = {**binding, **result, 'pdf_generated': False}
        elif args.action == 'print-stage-check':
            if args.settlement_receipt is None:
                raise ValueError('打印前检查须提供同案结算回执')
            stage, first_sha = card_stage_input(plan, binding, args.first_receipt, args.recipient_person_id)
            settlement = load(args.settlement_receipt)
            expected = {**binding, 'order_id': stage['order_id'], 'original_first_reply_sha256': first_sha,
                        'recipient_person_id': args.recipient_person_id, 'case_id': plan['case_id']}
            if (any(settlement.get(k) != v for k, v in expected.items() if k != 'adapter_sha256') or
                    settlement.get('state') != 'legacy_card_stage_verified' or settlement.get('verified') is not True or
                    settlement.get('dispatched') is not True):
                raise ValueError('打印前检查须引用同案已派发并回读的结算回执')
            result = native_call(args.tab_id, 'legacyOverseasPrintReadiness', plan, stage['order_id'],
                                 settlement.get('next_stage_serial'))
            record = {**binding, **result}
        elif args.action.startswith('card-stage-'):
            stage, original_sha = card_stage_input(plan, binding, args.first_receipt, args.recipient_person_id)
            if args.authorized_replacement_of and load(args.first_receipt).get('replaces_unknown_receipt_sha256') != replacement['replaces_unknown_receipt_sha256']:
                raise ValueError('另建学生单只允许继续该新单的结算')
            if amend and args.settlement_receipt:
                earlier_card = load(args.settlement_receipt)
                if (earlier_card.get('plan_sha256') != digest(args.amend_prior_plan) or
                        earlier_card.get('order_id') != amend['order_id'] or earlier_card.get('case_id') != plan['case_id'] or
                        earlier_card.get('verified') is not True or earlier_card.get('recipient_person_id') != args.recipient_person_id or
                        earlier_card.get('amount') != amend['plan']['amount']):
                    raise ValueError('结算调整须核对同单原金额和收款人')
                stage['previous_card_amount'] = earlier_card['amount']
            card_pending = pending.with_name(pending.stem + '-card.json')
            identity = {**binding, 'order_id': stage['order_id'], 'original_first_reply_sha256': original_sha,
                        'recipient_person_id': args.recipient_person_id}
            is_save = args.action == 'card-stage-save'
            if is_save:
                if not args.prepared:
                    raise ValueError('结算填写须用本案结算预检')
                previous = load(args.prepared)
                if any(previous.get(k) != v for k, v in identity.items()) or previous.get('state') != 'legacy_card_stage_prepared':
                    raise ValueError('结算预检不属于此同案订单')
                stage.update(prepared=previous['fingerprint'], marker=uuid.uuid4().hex)
                freeze(card_pending, {**identity, 'marker': stage['marker'], 'no_replay': True, 'created_at': stamp()})
            if args.action == 'card-stage-recover':
                previous = load(card_pending)
                if any(previous.get(k) != v for k, v in identity.items() if k != 'adapter_sha256'):
                    raise ValueError('结算原意图不属于此同案订单')
            try:
                result = native_call(args.tab_id, 'legacyOverseasCardStage', plan, stage, is_save)
            except (RuntimeError, OSError):
                result = {'state': 'legacy_card_stage_result_unknown', 'dispatched': None if is_save else False}
            raw_card = result.pop('raw_card_reply', None)
            if isinstance(raw_card,str):
                freeze(args.output.with_suffix('.private-reply.json'), {'raw':raw_card})
            record = {**identity, **result}
        else:
            payload = dict(plan)
            save = args.action == 'create'
            check_payees = args.action in {'payees', 'case-teacher-payee'}
            if args.action == 'case-teacher-payee':
                basic = load(Path(plan['original_form']))['basic']
                name, person_id = basic['teacher_name'], basic['teacher_id']
                if not re.fullmatch(r'[A-Za-z0-9]{3,24}', person_id) or not re.fullmatch(r'[^/#;!\r\n]{1,30}', name):
                    raise ValueError('本案老师身份无法核对')
                payload['travelers'] = [{'name': name, 'person_id': person_id}]
            if save:
                if not args.prepared:
                    raise ValueError('保存须独立只读预检回执')
                prepared = load(args.prepared)
                same_job(prepared)
                if (prepared.get('state') != 'legacy_draft_prepared' or prepared.get('dispatched') is not False or
                        any(prepared.get(k) != v for k,v in replacement.items()) or
                        prepared.get('replaces_unknown_receipt_sha256') != replacement.get('replaces_unknown_receipt_sha256') or
                        prepared.get('amended_order_id') != replacement.get('amended_order_id')):
                    raise ValueError('首步预检未通过')
                payload['prepared_fingerprint'] = prepared['fingerprint']
                payload['marker'] = uuid.uuid4().hex
                # Exclusive durable intent, even if the native call times out.
                pending.parent.mkdir(parents=True, exist_ok=True)
                _pin_plan(retained_plan, args.plan.read_bytes())
                freeze(pending, {**binding, **replacement, 'state': 'legacy_draft_intent', 'created_at': stamp(),
                                 'prepared_sha256': digest(args.prepared), 'no_replay': True,
                                 'marker': payload['marker']})
            call = 'legacyOverseasCheckPayees' if check_payees else 'legacyOverseasCreate'
            try:
                result = native_call(args.tab_id, call, payload, save, amend) if amend and call == 'legacyOverseasCreate' else native_call(args.tab_id, call, payload, save)
            except (RuntimeError, OSError):
                result = {'state': 'legacy_draft_result_unknown' if save else 'legacy_draft_read_failed',
                          'dispatched': None if save else False}
            record = {**binding, **result}
            if save:
                raw = record.pop('raw_first_stage_reply', None)
                if isinstance(raw, str):
                    freeze(args.output.with_suffix('.private-reply.json'), {'raw': raw})
                freeze(args.output.with_suffix('.response.json'), record)
                try:
                    record['readback'] = readback(args.tab_id, plan, amend['order_id'] if amend else result.get('order_id'))
                    if amend and result.get('order_id') != amend['order_id']:
                        record.update(state='legacy_amend_result_requires_lookup',ok=False)
                except (RuntimeError, OSError):
                    record['readback'] = {'query_ok': False, 'verified': False, 'matches': []}
        system_write = False
        if args.action in {'create', 'card-stage-save', 'funding-save'} and record.get('dispatched') is not False:
            system_write = True if record.get('readback', {}).get('verified') or record.get('verified') else None
        record.update(**replacement, reference_serial=plan['reference_serial'], case_id=plan['case_id'], observed_at=stamp(),
                      system_write=system_write)
        freeze(args.output, record)
        if args.action in {'funding-recover','funding-save'} and record.get('verified') is True:
            row=record['matches'][0]
            if row.get('serial') and row.get('status') in {'已提交','报销完成'}:
                archive=ROOT/'cases'/plan['case_id']/'legacy-submissions'
                archive.mkdir(exist_ok=True)
                target=archive/(row['order_id']+'.json')
                evidence={'case_id':plan['case_id'],'order':row,'observed_at':record['observed_at'],
                          'receipt_sha256':digest(args.output)}
                try:
                    freeze(target,evidence)
                except FileExistsError:
                    previous=load(target)
                    if previous['case_id']!=plan['case_id'] or any(previous['order'][k]!=row[k] for k in
                            ('order_id','serial','summary','amount','funding_code')):
                        raise ValueError('既有正式单记录与本次回读不一致，须核对')
    print(json.dumps({k: v for k, v in record.items() if k not in binding}, ensure_ascii=False))
    return 0 if (record.get('state') in {'legacy_draft_prepared', 'legacy_payees_checked', 'legacy_settlement_inputs_checked',
                                       'legacy_card_stage_prepared', 'legacy_card_stage_verified',
                                       'legacy_print_route_checked', 'legacy_print_content_returned','legacy_funding_prepared',
                                       'legacy_funding_verified'} or
                 args.action=='funding-save' and record.get('verified') is True or
                 record.get('readback', {}).get('verified') or args.action == 'recover' and record['readback']['query_ok']) else 2


if __name__ == '__main__':
    raise SystemExit(main())
