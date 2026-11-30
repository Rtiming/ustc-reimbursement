"""以单据类型和经费匹配有来源的报销选项，兼容既有表单。"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ROOT / 'data/option_profiles.json'
STAGE = 'options'
BASIC_OPTIONS = {
    'return_location': 't-td_point',
    'includes_project_leader_expenses': 't-is_have_changefee',
}
BOOLEAN_OPTIONS = {
    'contract_exists', 'fixed_asset_form_exists', 'delegate_finance_print',
    'includes_project_leader_expenses', 'paper_signature_required',
}
CONFIRMATION_OPTIONS = ('contract_exists', 'fixed_asset_form_exists')


def validate_value(name, value):
    if name in BOOLEAN_OPTIONS and type(value) is bool:
        return
    if name == 'return_location' and isinstance(value, str) and value.strip() and len(value) <= 100:
        return
    if name == 'acceptor_source' and value in ('project_advisor', 'case_confirmed'):
        return
    raise ValueError(f'无效的报销选项 {name}')


def sourced_options(options, *, fallback_source=None):
    if not isinstance(options, dict):
        raise ValueError('form.options须为对象')
    result = {}
    for name, row in options.items():
        if not isinstance(row, dict) and fallback_source:
            row = {'value': row, 'source': f'{fallback_source}.{name}'}
        if (not isinstance(row, dict) or set(row) != {'value', 'source'}
                or not isinstance(row['source'], str) or not row['source'].strip()):
            raise ValueError(f'报销选项 {name} 须有值和来源')
        validate_value(name, row['value'])
        result[name] = row
    return result


def resolve_options(form, *, profile_path=None):
    profiles = json.loads((profile_path or PROFILES).read_text(encoding='utf-8'))
    if profiles.get('schema') != 'ustc-option-profiles-v1':
        raise ValueError('报销选项配置版本不符')
    delivery = form.get('delivery', {})
    codes = [row['code'] for row in form.get('funding', []) if isinstance(row, dict) and 'code' in row]
    context = {'system_mode': form.get('system_mode', 'daily'),
               'originals_required': delivery.get('originals_required'),
               'funding': codes[0] if len(codes) == 1 else None}
    effective = {}
    for profile in profiles['profiles']:
        if all(context[key] == value for key, value in profile['match'].items()):
            effective.update(sourced_options(profile['options']))

    def legacy(name, value, source):
        if value is not None:
            validate_value(name, value)
            effective[name] = {'value': value, 'source': source}

    contract = form.get('contract', {})
    contract_value = contract.get('exists')
    contract_source = contract.get('source') or '本案原 contract.exists'
    # 旧建案只复制了当时的默认值，保留显式覆盖和任何已有合同的记录。
    default_contract = (contract_value is False and
                        contract_source.startswith('用户2026-10-08要求：合同默认无；'))
    if not default_contract:
        legacy('contract_exists', contract_value, contract_source)
    legacy('fixed_asset_form_exists', contract.get('fixed_asset_form_exists'),
           '本案原 contract.fixed_asset_form_exists')
    printing = delivery.get('delegate_finance_print')
    if (printing is not False or delivery.get('originals_required') is True
            or delivery.get('mode') not in ('self_print', None)
            or delivery.get('delegate_print_user_authority') or delivery.get('source')
            or 'delegate_finance_print' not in effective):
        legacy('delegate_finance_print', printing, delivery.get('source') or '本案原 delivery.delegate_finance_print')
    basic = form.get('basic', {}).get('fields', {})
    legacy('return_location', basic.get('t-td_point') or None, '本案原 basic.fields.t-td_point')
    fee = basic.get('t-is_have_changefee')
    if fee not in ('', None):
        if fee not in ('Y', 'N'):
            raise ValueError('项目负责人费用原选项须为 Y/N')
        legacy('includes_project_leader_expenses', fee == 'Y', '本案原 basic.fields.t-is_have_changefee')
    effective.update(sourced_options(form.get('options', {}), fallback_source='本案 form.options'))
    return effective


def option_value(options, name, default=None):
    return options.get(name, {}).get('value', default)


def needs_owner(options):
    return [key for key in CONFIRMATION_OPTIONS if option_value(options, key) is True]


def basic_targets(form, options):
    fields = {}
    for name, field in BASIC_OPTIONS.items():
        if name in options:
            value = option_value(options, name)
            fields[field] = ('Y' if value else 'N') if type(value) is bool else value
    source = option_value(options, 'acceptor_source')
    if not fields and not source:
        return None
    basic = form.get('basic', {})
    teacher_id, teacher_name = basic.get('teacher_id'), basic.get('teacher_name')
    return {'fields': fields, 'teacher_id': teacher_id, 'teacher_name': teacher_name,
            'apply_acceptor': bool(source)}


def option_plan(form):
    """绑定选项的全案身份，并保留纸质原件的既有打印授权。"""
    from submission_plan import validate_plan
    options = resolve_options(form)
    basic = form.get('basic', {}).get('fields', {})
    plan = {'case_id': form['case_id'], 'serial': form['serial'], 'amount': form['amount'],
            'contract_exists': False, 'delegate_finance_print': option_value(options, 'delegate_finance_print'),
            'summary': basic.get('t-abst'), 'phone': basic.get('t-req_mobile'),
            'source': '本案有来源的有效选项', 'submit_authorized': False}
    if not plan['summary'] or not plan['phone']:
        raise ValueError('选项阶段须有本案已核验的摘要和电话')
    if not needs_owner(options):
        validate_plan(plan, {**form, 'contract': {'exists': False}}, require_submit_authority=False)
    return options, plan
