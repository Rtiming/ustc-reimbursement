"""同案提交计划和动作授权；不访问浏览器、不修改计划或业务状态。"""
import json
import re
from pathlib import Path
from validate_config import money


def view_plan(form, expected_userid, source):
    """明细与列表导出复用同案绑定；最终批准仍明确关闭。

    submit_authorized沿用原动作验证合同，调用者只执行固定查看/导出动作。
    此计划不授予applicant-agree，也不替代打印的专属授权。
    """
    plan = {
        'case_id': form['case_id'], 'serial': form['serial'], 'amount': form['amount'],
        'summary': form['basic']['fields']['t-abst'],
        'phone': form['basic']['fields']['t-req_mobile'],
        'contract_exists': False, 'delegate_finance_print': False,
        'submit_authorized': True, 'applicant_agreement_authorized': False,
        'approval_opinion': '同意', 'expected_userid': expected_userid, 'source': source,
    }
    validate_plan(plan, form)
    return plan

def validate_plan(plan, form, *, require_submit_authority=True):
    if any(plan.get(k) != form.get(k) for k in ['case_id', 'serial']) or money(plan['amount']) != money(form['amount']):
        raise ValueError('提交计划案件、单号或金额不符')
    if (require_submit_authority and plan.get('submit_authorized') is not True) or not plan.get('source'):
        raise ValueError('提交须有本案用户明确授权')
    if plan.get('summary') != form['basic']['fields']['t-abst'] or plan.get('phone') != form['basic']['fields']['t-req_mobile']:
        raise ValueError('提交摘要或电话与本案已核验输入不符')
    if form.get('contract', {}).get('exists') is not False or plan.get('contract_exists') is not False:
        raise ValueError('本入口只支持已核对无合同的单据')
    if form.get('delivery', {}).get('originals_required') is True and plan.get('delegate_finance_print') is not False:
        # 本案当前用户明确改变打印选择时，保留原件事实并核验同案指示。
        binding=form.get('delivery',{}).get('delegate_print_user_authority')
        if not isinstance(binding,dict):raise ValueError('有原件交付必须不委托财务打印；本案另有用户明确打印安排时须绑定原话')
        import hashlib
        source=Path(binding['path'])
        if hashlib.sha256(source.read_bytes()).hexdigest()!=binding.get('sha256'):raise ValueError('本案打印安排来源SHA变化')
        authority=json.loads(source.read_text())
        if(authority.get('schema')!='ustc-delegate-print-user-authority-v1'or authority.get('case_id')!=form['case_id']
           or authority.get('serial')!=form['serial']or authority.get('delegate_finance_print')is not True or not authority.get('user_text')):
            raise ValueError('打印安排须绑定本案、原单和用户明确指示')
    if 'expected_userid' in plan and not re.fullmatch(r'[A-Za-z0-9]{2,40}', plan['expected_userid'] or ''):
        raise ValueError('提交账号必须是明确的原生工号')
    if 'department_approvers' in plan:
        choices = plan['department_approvers']
        funding = form.get('funding', [])
        if (not isinstance(choices, list) or len(choices) != len(funding)
                or any(not isinstance(a, dict) or set(a) != {'project', 'id', 'name', 'source'}
                       or a['project'] != f['code'] or not re.fullmatch(r'[A-Za-z0-9]{2,40}', a['id'] or '')
                       or not all(isinstance(a[k], str) and a[k].strip() for k in ('name', 'source'))
                       or (f.get('department_approver') and any(f['department_approver'].get(k) != a[k] for k in ('id', 'name')))
                       for a, f in zip(choices, funding))):
            raise ValueError('单位审批人计划须按本案经费逐项绑定原生工号、姓名和来源，不能覆盖已确认身份')
    return {'ok': True, 'case_id': form['case_id'], 'serial': form['serial'], 'system_write': False}


def validate_action_plan(plan, form, action):
    """只读检查不要求提交授权；草稿选项授权不扩展到发起或本人同意。"""
    result = validate_plan(plan, form, require_submit_authority=action not in {'inspect', 'workflow-inspect', 'options'})
    if action == 'options' and plan.get('submit_authorized') is not True and plan.get('draft_options_authorized') is not True:
        raise ValueError('保存草稿选项须有做单选项或提交授权')
    if 'fixed_asset_form_exists' in plan and (
            action not in {'inspect', 'options'} or plan['fixed_asset_form_exists'] is not False
            or plan.get('draft_options_authorized') is not True or plan.get('submit_authorized') is not False):
        raise ValueError('物资不入固定资产申请表选否只接受单独的草稿选项授权')
    return result
