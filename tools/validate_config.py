#!/usr/bin/env python3
"""在任何浏览器写入前校验参数；只支持本次实测的日常报销支付方式。"""
import re
import hashlib
import json
from collections import Counter
from decimal import Decimal
from pathlib import Path


def money(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d+(?:\.\d{1,2})?', value):
        raise ValueError('金额必须是非负金额字符串，最多两位小数')
    return Decimal(value)


def validate_basic_fields(basic, *, require_native_fields=True):
    """仅校验基本信息，不需单号；新草稿可在本地预检，不补未知字段。"""
    if not isinstance(basic, dict):
        raise ValueError('基本信息须为对象')
    teacher = basic.get('teacher_id', '')
    name = basic.get('teacher_name')
    if not isinstance(teacher, str) or not re.fullmatch(r'[A-Za-z0-9]+', teacher) or teacher.upper().startswith(('PB', 'SA', 'SB', 'BA')) or not isinstance(name, str) or not name.strip():
        raise ValueError('需要已确认教师证明人的姓名和工号，不使用学生工号代替')
    fields = basic.get('fields', {})
    allowed = {'t-abst', 't-req_mobile', 't-req_tele', 't-is_have_changefee', 't-td_point', 't-cl_abst'}
    if not isinstance(fields, dict) or set(fields) - allowed or any(not isinstance(v, str) for v in fields.values()):
        raise ValueError('基本字段超出已接通目录或不是字符串')
    if not fields.get('t-abst', '').strip() or not (fields.get('t-req_mobile', '').strip() or fields.get('t-req_tele', '').strip()):
        raise ValueError('需要报销摘要和至少一种联系方式')
    for key, values in [('t-is_have_changefee', {'N', 'Y'}), ('t-td_point', {'退单地点', '退单地点2'})]:
        if (require_native_fields or key in fields) and fields.get(key) not in values:
            raise ValueError('基本信息原生必填选项缺失或未接通：' + key)
    return basic


def validate_corporate_payments(payments, total):
    """Only complete, evidenced company remittances; never fabricate a person binding."""
    if not isinstance(payments, list) or not payments:
        raise ValueError('对公付款须为非空列表')
    identities, users = [], set()
    for p in payments:
        if isinstance(p, dict) and p.get('mode') == 'bank_transfer':
            if (not isinstance(p.get('name'),str) or not p['name'].strip()
                    or not re.fullmatch(r'[A-Za-z0-9]+',p.get('person_id','')) or money(p.get('amount'))<=0
                    or any(k in p for k in ['bank_account','bank_name'])):
                raise ValueError('混合支付个人收款须姓名、工号及正金额，银行卡从原生候选核实')
            continue
        if not isinstance(p, dict) or p.get('mode') != 'corporate_transfer':
            raise ValueError('对公混合支付只支持个人转卡和对公转账')
        for key in ['name', 'bank_name']:
            if (not isinstance(p.get(key), str) or not p[key].strip()
                    or p[key] != p[key].strip() or re.search(r'[\x00-\x1f\x7f]', p[key])):
                raise ValueError('对公收款名称或开户行不完整')
        account = p.get('bank_account')
        if (not isinstance(account, str) or not re.fullmatch(r'[0-9 ]+', account)
                or not re.fullmatch(r'[0-9]{12,30}', account.replace(' ', ''))):
            raise ValueError('对公账号只允许12至30位数字及ASCII格式空格')
        if 'person_id' in p:
            raise ValueError('对公收款不使用或伪造个人工号')
        if not isinstance(p.get('expected_userid'), str) or not re.fullmatch(r'[A-Za-z0-9]+', p['expected_userid']):
            raise ValueError('对公付款须明确本案当前登录工号')
        users.add(p['expected_userid'])
        refs = p.get('source_refs')
        if (not isinstance(refs, list) or not refs or any(not isinstance(ref, str) or not ref.strip() for ref in refs)
                or len(refs) != len(set(refs))):
            raise ValueError('对公收款信息须引用本案已核来源')
        if money(p.get('amount')) <= 0:
            raise ValueError('对公付款金额须大于0')
        if 'remark' in p and (not isinstance(p['remark'], str)
                or sum(2 if ord(ch) > 255 else 1 for ch in p['remark']) > 25
                or re.search(r'[\x00-\x1f\x7f]', p['remark'])):
            raise ValueError('对公附言须为不超过25字符单位的单行短文本')
        identities.append((p['name'], p['bank_name'], account.replace(' ', '')))
    personal=[p['person_id'] for p in payments if p['mode']=='bank_transfer']
    if len(personal)!=len(set(personal)):raise ValueError('混合支付个人收款重复')
    if len(users) != 1:
        raise ValueError('对公付款的本案登录工号须一致')
    if len(identities) != len(set(identities)) or len({x[2] for x in identities}) != len(identities):
        raise ValueError('对公收款账户重复，须按已核对象合并')
    if sum((money(p['amount']) for p in payments), Decimal('0')) != money(total):
        raise ValueError('对公付款合计与报销总额不符')
    return payments


def require_total(rows, total, name):
    if sum((money(row['amount']) for row in rows), Decimal(0)) != total:
        raise ValueError(name + '合计与报销总额不符')


def validate_payments(c):
    """仅依赖净申报额和本案收款安排。"""
    payments = c.get('payments', [])
    if not isinstance(payments, list) or any(not isinstance(p, dict) for p in payments):
        raise ValueError('payments须为收款明细列表')
    amount = c['amount']
    require_total(payments, money(amount), 'payments')
    corporate = any(p.get('mode') == 'corporate_transfer' for p in payments)
    if corporate:
        validate_corporate_payments(payments, amount)
    for p in [p for p in payments if p.get('mode')!='corporate_transfer']:
        if p['mode'] not in ['bank_transfer', 'corporate_card']:
            raise ValueError('该支付方式未实测接通：' + p['mode'])
        if not p.get('name') or not re.fullmatch(r'[A-Za-z0-9]+', p.get('person_id', '')) or money(p['amount']) <= 0:
            raise ValueError('收款人姓名、工号或金额不完整')
    duplicates = [k for k, n in Counter((p['mode'], p['person_id']) for p in payments if p.get('mode')!='corporate_transfer').items() if n > 1]
    if duplicates:
        raise ValueError('同一收款人同一支付方式应合并：' + str(duplicates))
    cards = [p for p in payments if p['mode'] == 'corporate_card']
    if len(cards) > 1:
        raise ValueError('多条公务卡选择尚待实测，请分案适配后再启用')
    for p in cards:
        t = p.get('transaction', {})
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', t.get('date', '')) or not t.get('merchant') or not re.fullmatch(r'\d{4}', t.get('card_suffix', '')):
            raise ValueError('公务卡唯一匹配条件不完整')
        if money(t.get('search_amount', p['amount'])) < money(p['amount']):
            raise ValueError('公务卡实报金额不能超过消费金额')
    return payments


def validate_budget_mode(c):
    mode = c.get('budget_allocation_mode', 'manual')
    if mode not in ['manual', 'system_default_single_funding']:
        raise ValueError('未知预算分配模式')
    automatic = mode == 'system_default_single_funding'
    if automatic and (len(c.get('funding', [])) != 1 or c.get('expense_allocations')
                      or c.get('funding_policy', {}).get('invoice_level_required')):
        raise ValueError('系统自动预算仅用于单经费且无逐票限制的案件，不同时填写手工分摊')
    return automatic


def validate_expenses(c, *, automatic=None):
    """预算只依赖已确认经费和净申报额。"""
    automatic = validate_budget_mode(c) if automatic is None else automatic
    funds = c['funding']
    allocations = c.get('expense_allocations', [])
    if not isinstance(allocations, list) or any(not isinstance(row, dict) for row in allocations):
        raise ValueError('expense_allocations须为预算分摊列表')
    if not automatic:
        require_total(allocations, money(c['amount']), 'expense_allocations')
    codes = [f['code'] for f in funds]
    for f in funds:
        if not automatic and sum((money(x['amount']) for x in allocations if x['project'] == f['code']), Decimal(0)) != money(f['amount']):
            raise ValueError('经费卡分摊合计不符：' + f['code'])
    if any(x['project'] not in codes for x in allocations):
        raise ValueError('分摊包含配置以外的经费卡')
    leaves = [(x['project'], x['subject'], x['budget']) for x in allocations]
    if len(leaves) != len(set(leaves)):
        raise ValueError('费用分摊预算叶节点重复')
    return allocations


def validate(c):
    """保留提交前的全案校验，分阶段操作走validate_stage。"""
    if c.get('system_mode') == 'remuneration':
        from finance_remuneration_save import validate_bound_case
        validate_bound_case(c)
        validate_basic_fields(c.get('basic', {}))
        if c.get('payments') or c.get('pre_review') or len(c.get('funding', [])) != 1 or money(c['funding'][0]['amount']) != money(c['amount']):
            raise ValueError('薪酬须本项单经费、无重复普通转卡及额外预审')
        return c
    if c.get('system_mode', 'daily') != 'daily':
        raise ValueError('系统模式尚未实测接通：' + str(c['system_mode']))
    if not c.get('case_id') or not isinstance(c.get('serial'), str) or not re.fullmatch(r'\d+', c['serial']):
        raise ValueError('必须给案件标识和当前系统单号')
    total = money(c['amount'])
    if total <= 0:
        raise ValueError('报销金额须大于0')
    validate_categories(c.get('expense_categories', []))
    validate_basic_fields(c.get('basic', {}), require_native_fields=False)
    automatic = validate_budget_mode(c)
    validate_payments(c)
    validate_funding(c, require_native_fields=False)
    validate_expenses(c, automatic=automatic)
    return c


def validate_categories(plans):
    """分类更正独立于预算分配；冻结真实分组、整组金额及逐票GUID。"""
    if not isinstance(plans,list): raise ValueError('费用分类须为列表')
    groups=[]; guids=[]
    for p in plans:
        if not isinstance(p,dict) or set(p)-{'group_key', 'family_scope'}!={'group','subject','subject_name','amount','invoice_guids','source'}:
            raise ValueError('费用分类字段不完整或含未知字段')
        if (not isinstance(p['group'],str) or not p['group'].strip() or len(p['group'])>80 or re.search(r'''[\r\n'"<>!&]''',p['group'])
            or not isinstance(p['subject'],str) or not re.fullmatch(r'[0-9]{5,12}',p['subject'])
            or not isinstance(p['subject_name'],str) or not p['subject_name'].strip()
            or not isinstance(p['source'],str) or not p['source'].strip() or money(p['amount'])<=0):
            raise ValueError('费用分类须有实际分组、科目、金额及依据')
        ids=p['invoice_guids']
        if not isinstance(ids,list) or not ids or len(ids)>100 or any(not isinstance(x,str) or not re.fullmatch(r'[A-F0-9]{32}',x) for x in ids):
            raise ValueError('费用分类须冻结完整发票GUID')
        if 'group_key' in p and (not isinstance(p['group_key'],str) or not re.fullmatch(re.escape(p['group'])+r'!P!\w{1,40}',p['group_key'])):
            raise ValueError('分类原生分组键不符')
        if 'family_scope' in p:
            scope = p['family_scope']
            if (not isinstance(scope, dict) or len(scope) != 2 or scope.get(p.get('group_key')) != ids
                    or any(not re.fullmatch(re.escape(p['group'])+r'!P!\w{1,40}', key)
                           or not isinstance(members, list) or not members
                           or any(not isinstance(g, str) or not re.fullmatch(r'[A-F0-9]{32}', g) for g in members)
                           for key, members in scope.items())):
                raise ValueError('同名费用分组须冻结完整的双组票据范围')
            union = [g for members in scope.values() for g in members]
            if len(union) > 16 or len(union) != len(set(union)):
                raise ValueError('同名费用分组的票据范围重复或超限')
        groups.append(p.get('group_key',p['group']));guids.extend(ids)
    if len(groups)!=len(set(groups)) or len(guids)!=len(set(guids)):raise ValueError('费用分类分组或发票GUID重复')


def validate_context(c):
    """原生只读和分阶段入口共用的最小案件身份、金额合同。"""
    if (not isinstance(c.get('case_id'), str) or not c['case_id'].strip()
            or not isinstance(c.get('serial'), str) or not re.fullmatch(r'[0-9]+', c['serial'])
            or c.get('system_mode', 'daily') not in {'daily', 'remuneration'} or money(c.get('amount')) <= 0):
        raise ValueError('读取栏目须有明确案件、单号、日常模式和正金额')
    if c.get('system_mode') == 'remuneration':
        from finance_remuneration_save import validate_bound_case
        validate_bound_case(c)
    return c


def validate_funding(c, *, require_native_fields=True):
    """先选择实际项目，才会生成费用预算树。"""
    funds = c.get('funding')
    if not isinstance(funds, list) or not funds:
        raise ValueError('须有已核对的经费项目')
    if require_native_fields and any(not isinstance(item, dict) or not isinstance(item.get('code'), str)
            or not re.fullmatch(r'[A-Za-z0-9]+', item['code']) or money(item.get('amount')) <= 0 for item in funds):
        raise ValueError('经费项目代码或金额不完整')
    codes = [item['code'] for item in funds]
    if len(set(codes)) != len(codes):
        raise ValueError('重复经费卡')
    require_total(funds, money(c['amount']), 'funding')


def verify_explanation_source(notes, path):
    if notes.get('source_file'):
        source = (path.parent / notes['source_file']).resolve()
        text = source.read_text(encoding='utf-8').rstrip('\r\n')
        digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
        if text != notes.get('general') or digest != notes.get('source_text_sha256'):
            raise ValueError('说明定稿与配置不同，请先运行 set_case_explanation.py 更新配置')


def validate_notes(c, path):
    notes = c.get('explanations', {})
    if not isinstance(notes, dict) or not isinstance(notes.get('general'), str):
        raise ValueError('说明须含正文')
    cards = notes.get('card_notes', [])
    if not isinstance(cards, list) or any(not isinstance(row, dict) or not isinstance(row.get('text'), str) for row in cards):
        raise ValueError('公务卡说明须为带正文的列表')
    if notes.get('record_only') is not True and not any(x.strip() for x in [notes['general'], *(r['text'] for r in cards)]):
        raise ValueError('同步说明前须有最终正文')
    verify_explanation_source(notes, path)


def validate_pre_review(c):
    rows = c.get('pre_review', [])
    if (not isinstance(rows, list) or len(rows) > 4
            or any(not isinstance(row, dict) or not isinstance(row.get('id'), str)
                   or not re.fullmatch(r'[A-Za-z0-9]{2,40}', row['id'])
                   or not isinstance(row.get('name'), str) or not row['name'].strip()
                   or re.search(r'[\r\n/]', row['name']) for row in rows)):
        raise ValueError('预审人须为本案已确认的工号和姓名，最多四项')


# 共同依赖为同案身份、已绑定单号和正净额。这里登记各阶段的额外依赖。
STAGE_INPUTS = {
    'basic': ('basic',),
    'funding': ('funding',),
    'categories': ('funding', 'expense_categories'),
    'expenses': ('funding', 'expense_allocations', 'budget_allocation_mode'),
    'payments': ('payments',),
    'notes': ('explanations',),
    'pre-review': ('pre_review',),
    'options': ('delivery', 'contract', 'options', 'basic.fields'),
}


def validate_stage(c, stage, path):
    if stage not in STAGE_INPUTS:
        raise ValueError('未知分阶段校验')
    validate_context(c)
    if c.get('system_mode') == 'remuneration' and stage not in {'basic', 'funding'}:
        raise ValueError('薪酬仅复用基本信息和经费阶段')
    if stage == 'basic':
        validate_basic_fields(c.get('basic', {}))
    elif stage in {'funding', 'categories', 'expenses'}:
        validate_funding(c)
        if stage == 'categories':
            plans = c.get('expense_categories', [])
            validate_categories(plans)
            if plans and (len(c['funding']) != 1 or c.get('funding_policy', {}).get('invoice_level_required')):
                raise ValueError('整组分类保存须为无逐票限制的单经费')
        elif stage == 'expenses':
            validate_expenses(c)
    elif stage == 'payments':
        validate_payments(c)
    elif stage == 'notes':
        validate_notes(c, path)
    elif stage == 'pre-review':
        validate_pre_review(c)
    else:
        from finance_options import option_plan
        option_plan(c)
    return c


def stage_readiness(c, path):
    readiness = {}
    try:
        validate_context(c)
        candidate_available = c.get('system_mode', 'daily') == 'daily'
    except (ValueError, KeyError, TypeError, OSError):
        candidate_available = False
    for stage, inputs in STAGE_INPUTS.items():
        entry = {'input_ready': False, 'depends_on': ['case_id', 'serial', 'amount', *inputs]}
        if stage == 'categories':
            entry['read_only_available'] = candidate_available
        if c.get('system_mode') == 'remuneration' and stage not in {'basic', 'funding'}:
            entry['status'] = 'not_applicable'
        elif not c.get('serial'):
            entry['status'] = 'awaiting_serial'
        else:
            try:
                validate_stage(c, stage, path)
                entry.update(input_ready=True, status='ready')
                if stage == 'notes' and c.get('explanations', {}).get('record_only') is True:
                    entry.update(input_ready=False, status='record_only')
                elif stage == 'categories' and not c.get('expense_categories'):
                    entry.update(input_ready=False, status='no_frozen_plan')
                elif stage == 'options':
                    from finance_options import needs_owner, resolve_options
                    if needs_owner(resolve_options(c)):
                        entry.update(input_ready=False, status='owner_confirmation_required', read_only_available=True)
            except (ValueError, KeyError, TypeError, OSError) as error:
                entry.update(status='missing_or_invalid_inputs', error=str(error))
        readiness[stage] = entry
    return readiness


def load_context(path):
    return validate_context(json.loads(Path(path).read_text(encoding='utf-8')))


def load_stage(path, stage):
    path = Path(path).resolve()
    return validate_stage(json.loads(path.read_text(encoding='utf-8')), stage, path)


def load_funding(path):
    return load_stage(path, 'funding')


def load_basic(path):
    return load_stage(path, 'basic')


def load(path):
    """全案旧调用继续核对外部定稿正文与内嵌正文一致。"""
    path = Path(path).resolve()
    c = validate(json.loads(path.read_text(encoding='utf-8')))
    verify_explanation_source(c.get('explanations', {}), path)
    return c
