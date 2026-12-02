"""固定阶段的HTTP写入及独立回读合同；复用原stage/pending/record_result入口。"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from datetime import datetime

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))
STAGES = ('basic', 'funding', 'categories', 'expenses', 'payments', 'notes', 'pre-review')
READ_DOMAINS = {'basic':'basic', 'funding':'categories', 'categories':'used_invoices', 'expenses':'categories', 'payments':'payments', 'notes':'notes', 'pre-review':'pre_review'}
SCHEMA = 'ustc-native-stage-v1'


def interface_recovery_plan(pending, original_input, *, own_reader=False):
    """只生成原单换页核对指引；不执行开页、释放pending或重放阶段。"""
    case = original_input['case_id']
    stage = original_input['stage']
    if (original_input.get('schema') != SCHEMA or stage not in STAGES
            or pending.get('operation') != 'step:'+stage
            or pending.get('verification',{}).get('stage') != stage
            or pending.get('case_id') != case or pending.get('serial') != original_input['serial']):
        raise ValueError('换页指引须绑定同案同号的原阶段输入')
    tab, who = original_input['tab_id'], original_input['expected_userid']
    job = Path(pending['output_directory']).name
    read = {'case_id':case, 'action':stage+'-prepare' if own_reader else 'bill-read',
            'expected_userid':who}
    if not own_reader:
        read['domain'] = READ_DOMAINS[stage]
    return {
        'schema':'ustc-stage-interface-recovery-guide-v1', 'guidance_only':True,
        'system_write':False, 'pending_preserved':True, 'automatic_retry':False,
        'case_id':case, 'serial':original_input['serial'], 'original_job_id':job,
        'when':'旧页唤醒后仍不可用，或本案明确要求新开界面时；不在旧页反复大读取',
        'steps':[
            {'tool':'reimbursement_result', 'arguments':{'case_id':case,'job_id':job},
             'reason':'先确认原脚本是否结束；未结束只恢复原marker，不重发'},
            {'tool':'reimbursement_access', 'arguments':{'case_id':case,'action':'check-page',
                'tab_id':tab,'expected_userid':who,'execute':False},
             'reason':'区分连接、冻结、登录及预览故障；冻结先wake-interface恢复原文档'},
            {'tool':'reimbursement_access', 'arguments':{'case_id':case,'action':'new-interface',
                'tab_id':tab,'silent':True,'separate_window':True,'execute':True},
             'needed_inputs':['稳定开页request_id','当前盘点中旧tab仍存在；否则省略tab_id'],
             'reason':'只开一个独立入口并保留原页；超时沿原job recover-interface，不再开窗'},
            {'tool':'reimbursement_access', 'arguments':{'case_id':case,'action':'ensure','execute':True},
             'needed_inputs':['开页回执的实际new_tab_id作为tab_id','实际namespace/window绑定'],
             'reason':'核新页登录；ensure不接expected_userid参数，账号沿本案配置核对'},
            {'tool':'reimbursement_access', 'arguments':{'case_id':case,'action':'check-backend',
                'expected_userid':who,'execute':False},
             'needed_inputs':['已认证业务页实际tab_id','实际namespace/window绑定'],
             'reason':'核本人及真实后端；开页成功或缓存用户名不能代替此项'},
            {'tool':'reimbursement_business', 'arguments':read,
             'needed_inputs':['已认证业务页实际tab_id','稳定独立读取request_id'],
             'reason':'按本案原单号和金额固定HTTP独立回读，不要求旧预览可用、不进入编辑或保存'},
        ],
        'completion':{
            'saved':'目标值及未改字段完整匹配后，引用新回读走原record_result核验合同',
            'unchanged_or_partial':'当前值仍空、未变或仅部分匹配时保留原pending和原响应；不据此推定原保存未派发',
            'unresolved':'原响应丢失且当前值不匹配时仍未恢复保存；继续诊断原保存合同，不报告做单完成',
        },
        'guide':'docs/后台开页与原单续办.md',
    }


def stage_form(path, stage):
    from validate_config import load_stage
    return load_stage(path, stage)


def stage_contract(stage):
    return json.loads((ROOT / ('data/finance_' + stage.replace('-','_') + '_contract.json')).read_text())


def contract_key(stage):
    return stage.replace('-','_') + '_contract'


def category_contracts():
    domains = json.loads((ROOT/'data/finance_business_contracts.json').read_text())['domains']
    return {'amount_contract': stage_contract('amount'), 'submission_contract': stage_contract('submission'),
            'basic_contracts': domains['basic'], 'used_contracts': domains['used_invoices']}


def stage_values(form, stage):
    implicit={}
    if stage in {'funding','expenses'}and form.get('budget_allocation_mode')=='system_default_single_funding':
        implicit={'amount_contract':stage_contract('amount'),'submission_contract':stage_contract('submission'),
                  'basic_contracts':json.loads((ROOT/'data/finance_business_contracts.json').read_text())['domains']['basic']}
    if stage in {'funding','expenses'} and form.get('system_mode')=='remuneration':
        from finance_native_remuneration import verify_bound_case
        from finance_native_create import checked
        if form.get('budget_allocation_mode')!='system_default_single_funding' or len(form['funding'])!=1 or form.get('expense_allocations'):raise ValueError('薪酬经费仅支持已核单经费默认分配')
        verify_bound_case(form)
        plan=form['remuneration']['creation_plan'];original=checked({'path':plan['plan'],'sha256':plan['sha256']})
        implicit.update(system_mode='remuneration',activity=original['activity'],remuneration_contract=original['remuneration_contract'],remuneration_native_source=form['remuneration']['native_acknowledgement'])
    if stage == 'categories':
        return {'expense_categories': form.get('expense_categories', []), 'funding': form['funding'],
                'funding_policy': form.get('funding_policy', {}), **category_contracts()}
    if stage == 'basic': return {'basic':form['basic']}
    if stage == 'funding': return {**implicit,'funding':form['funding'],'budget_allocation_mode':form.get('budget_allocation_mode','manual'),'expense_allocations':form.get('expense_allocations',[]),'funding_policy':form.get('funding_policy',{})}
    if stage == 'payments': return {'payments':form['payments'],**({'draft_context_contract':stage_contract('payments')['draft_context_contract']}if stage_contract('payments').get('draft_context_contract')else{}),**({'corporate_contract':json.loads((ROOT/'data/finance_corporate_contract.json').read_text())}if any(p.get('mode')=='corporate_transfer'for p in form['payments'])else{}),**({'card_contract':json.loads((ROOT/'data/finance_card_contract.json').read_text())}if any(p.get('mode')=='corporate_card'for p in form['payments'])else{})}
    if stage == 'notes': return {'explanations':form.get('explanations',{})}
    if stage == 'pre-review': return {'pre_review':form.get('pre_review',[])}
    return {**implicit,**{key:form.get(key,default) for key,default in [
        ('funding',[]),('expense_allocations',[]),('funding_policy',{}),('budget_allocation_mode','manual')]}}


def notes_item_values(form, xtype):
    """特殊事项说明：取本案逐项定稿正文，总是写入（不受总体说明record_only限制）。"""
    item=(form.get('explanations',{}).get('items')or{}).get(xtype)
    if not isinstance(item,dict)or not isinstance(item.get('text'),str)or not item['text'].strip():raise ValueError('本案未登记该特殊事项的定稿说明')
    return {'explanations':{'general':item['text'],'card_notes':[],'record_only':False},'notes_xtype':xtype}


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def frozen_json(path, value):
    text = json.dumps(value, ensure_ascii=False, indent=2) + '\n'
    if path.exists():
        if path.read_text() != text: raise ValueError('原阶段输入漂移，不覆盖')
    else:
        with path.open('x', encoding='utf-8', newline='\n') as stream: stream.write(text)
        path.chmod(0o600)


def command(service, request, folder):
    bundle, paths = service.resolve(request['case_id'])
    freeze_input(bundle, paths, request, folder, service=service)
    return [service.python,str(ROOT/'tools/finance_native_stage.py'),'--input',str(folder/'native-stage-input.json'),
            '--output',str(folder/'output.json')]


def freeze_input(bundle, paths, request, folder, *, service=None):
    from validate_config import money
    from finance_http import source
    from reimburse import guard_step
    p = request['parameters']; stage = p.get('stage')
    if stage not in STAGES or set(p) - {'stage','tab_id','noop_only','notes_xtype'}or type(p.get('noop_only',False))is not bool: raise ValueError('未知HTTP阶段或参数')
    if 'notes_xtype'in p and(stage!='notes'or not isinstance(p['notes_xtype'],str)or not re.fullmatch(r'([A-Za-z][A-Za-z0-9_]{1,60})&\1',p['notes_xtype'])):raise ValueError('特殊事项说明仅notes阶段及学校确认页列出的事项标识')
    form = stage_form(paths['form'], stage)
    if form['case_id'] != request['case_id']: raise ValueError('本案标识不同')
    guard_step(form, stage, notes_item=bool(p.get('notes_xtype')))
    user = request.get('account_userid') or form.get('expected_userid') or os.environ.get('REIMBURSEMENT_EXPECTED_USERID')
    if not (user is None and request['execute'] is False) and (not isinstance(user, str) or not re.fullmatch(r'[A-Za-z0-9]{2,40}', user)):
        raise ValueError('本案须登记expected_userid')
    if os.environ.get('REIMBURSEMENT_EXPECTED_USERID') not in (None,user): raise ValueError('本案与执行会话账号不同')
    tab = p.get('tab_id')
    if request['execute'] and (not isinstance(tab,str) or not re.fullmatch(r'\d+',tab)):
        raise ValueError('实际阶段执行须明确tab_id')
    domains = json.loads((ROOT/'data/finance_business_contracts.json').read_text())['domains']
    contracts = domains['funding' if stage == 'funding' else READ_DOMAINS[stage]]
    if stage == 'funding' and form.get('system_mode','daily') not in {'daily','remuneration'}:
        raise ValueError('原生经费阶段当前仅适配日常报销，薪酬项目须另核原生合同')
    value = {'schema':SCHEMA,'bound_procedures':True,'stage':stage,'case_id':request['case_id'],'serial':form['serial'],
             'expected_userid':user,'expected_amount':str(money(form['amount']).quantize(money('0.01'))),
             contract_key(stage):stage_contract(stage),
             'contracts':contracts,'bundle':str(bundle),'form_sha256':digest(paths['form']),
             'tab_id':tab,'execute':request['execute'],'request_id':request['request_id'],'noop_only':p.get('noop_only',False)}
    value.update(stage_values(form, stage))
    if stage == 'categories' and any(p.get('family_scope') for p in value['expense_categories']):
        from category_intents import acknowledged_claim_amounts, bound_tickets
        tickets = bound_tickets(json.loads(paths['invoices'].read_text()))
        amounts = acknowledged_claim_amounts(paths, form, tickets)
        value['category_claim_amounts'] = {
            row['guid']: {'face': row['amount'], 'claim': str(amounts[row['guid']])}
            for row in tickets.values()
        }
    if stage=='notes'and p.get('notes_xtype'):value.update(notes_item_values(form,p['notes_xtype']))
    if stage=='payments':
        from finance_business_api import payment_read_interval,payment_read_recoveries
        from finance_settlement_reference import resolve as settlement_references
        value['payments']=settlement_references(service,request['case_id'],value['payments'],user)
        value['payment_binding_interval_ms']=payment_read_interval(paths['case'])
        value['read_recovery_attempts']=payment_read_recoveries(paths['case'])
    if stage in {'funding','expenses'}and json.loads(paths['invoices'].read_text()).get('native_allowance_source'):
        from finance_allowance import funding_context
        value['allowance_native_source']=funding_context(json.loads(paths['invoices'].read_text()),form)
    if stage in {'funding','expenses'}and json.loads(paths['invoices'].read_text()).get('native_domestic_allowance_source'):
        from finance_domestic_allowance import funding_context
        value['domestic_allowance_source']=funding_context(json.loads(paths['invoices'].read_text()),form)
    if stage=='basic':
        repair_binding=json.loads(paths['case'].read_text()).get('material_context',{}).get('basic_file_count_repair_source')
        if repair_binding:
            from finance_native_create import checked
            proof=checked(repair_binding);observed=proof.get('result',{});sections=observed.get('sections',[])
            rows=[row for section in sections if section.get('funcno')=='60'and section.get('kind')=='form'for row in section.get('rows',[])]
            if(proof.get('phase')!='script_completed'or observed.get('action')!='bill-read'or observed.get('domain')!='basic'
               or observed.get('complete')is not True or observed.get('system_write')is not False
               or any(observed.get(k)!=value[k]for k in ['case_id','serial','expected_userid'])or len(rows)!=1
               or money(observed.get('bill',{}).get('t.total_amt','').replace(',',''))!=money(form['amount'])
               or rows[0].get('REAL_SNO')!=user or rows[0].get('ABST')!=form['basic']['fields']['t-abst']
               or rows[0].get('LC_ACCEPTER')!=form['basic']['teacher_id']or not re.fullmatch(r'\d{1,4}',rows[0].get('FILE_NUM',''))):raise ValueError('纸质附件数量修复须本案既有完整字段回执')
            value['protected_file_count_repair']={'source':repair_binding,'original_count':rows[0]['FILE_NUM']}
        state=json.loads(paths['state'].read_text());binding=state.get('basic_identity_repair_required')
        if binding:
            from finance_native_create import checked
            acknowledged=checked(binding);proof=acknowledged.get('native_stage_readback',{})
            if(acknowledged.get('case_id')!=request['case_id']or acknowledged.get('serial')!=form['serial']or
               acknowledged.get('outcome')!='needs_correction'or proof.get('identity_repair',{}).get('original_id')!=user):raise ValueError('原受保护身份修复证据不符')
            value['protected_identity_repair']=proof['identity_repair']
    if stage == 'funding': value['budget_contracts'] = domains['categories']
    adapter = folder/'native-stage-adapter.js'
    code = source(stage)
    if adapter.exists():
        if adapter.read_text() != code: raise ValueError('原阶段适配器源码漂移，不覆盖')
    else:
        with adapter.open('x',encoding='utf-8',newline='\n') as stream: stream.write(code)
        adapter.chmod(0o600)
    value['adapter_sha256'] = digest(adapter)
    frozen_json(folder/'native-stage-input.json', value)
    return folder/'native-stage-input.json'


def run(input_path, output, *, runtime=None,recover=False):
    from operator_support import bundle, check
    from reimburse import begin_write, guard_step
    from finance_http import source
    c = json.loads(input_path.read_text()); stage = c['stage']
    if c.get('protected_file_count_repair'):
        from finance_native_create import checked
        checked(c['protected_file_count_repair']['source'])
    if c.get('schema') != SCHEMA or stage not in STAGES: raise ValueError('阶段输入合同不符')
    from finance_frozen_recovery import frozen_text
    adapter = input_path.parent/'native-stage-adapter.js'
    if not adapter.is_file():raise ValueError('原阶段适配器源码缺失')
    adapter_source = frozen_text(adapter,c.get('adapter_sha256'),error='原阶段适配器源码已变化，不执行新源码或覆盖原任务')
    _, paths = bundle(c['bundle']); form = stage_form(paths['form'], stage); guard_step(form, stage, notes_item=bool(c.get('notes_xtype')))
    if (form['case_id'] != c['case_id'] or form['serial'] != c['serial'] or digest(paths['form']) != c['form_sha256']):
        raise ValueError('本案输入已变化')
    if recover:
        return recover_original(input_path,output,c,paths)
    if hashlib.sha256(source(stage).encode()).hexdigest() != c['adapter_sha256']:
        raise ValueError('当前适配器源码已变化，请重新准备新的阶段任务')
    expected_values = stage_values(form, stage)
    if stage=='notes'and c.get('notes_xtype'):expected_values={**expected_values,'explanations':notes_item_values(form,c['notes_xtype'])['explanations']}
    current_values = {k: c.get(k) for k in expected_values}
    if stage == 'payments':
        from finance_settlement_reference import original_payments
        current_values['payments'] = original_payments(current_values['payments'])
    if (c[contract_key(stage)] != stage_contract(stage)
            or current_values != expected_values
            or c['contracts'] != json.loads((ROOT/'data/finance_business_contracts.json').read_text())['domains']['funding' if stage == 'funding' else READ_DOMAINS[stage]]
            or stage == 'funding' and c['budget_contracts'] != json.loads((ROOT/'data/finance_business_contracts.json').read_text())['domains']['categories']):
        raise ValueError('本案输入或固定接口合同已变化')
    if not c['execute']:
        result = {'ok':True,'state':'preview','stage':stage,'execute':False,'business_transport':'native_http',
                  'steps':['原字段及原生规则预检','冻结原计划与写入意图','同号同金额草稿重核','单次保存','独立HTTP回读后登记'],
                  'needed_inputs':([] if c['expected_userid'] else ['expected_userid']) + ([] if c['tab_id'] else ['tab_id']),
                  'system_write':False,'requires_independent_readback':True}
        frozen_json(output,result); return 0
    pending = paths['state'].parent/'pending_write.json'
    if pending.exists(): raise ValueError('原写入尚未独立回读；只恢复原意图，不重发')
    report = check(c['bundle'], validation_stage=stage)
    if not report['ok']: raise ValueError('本案基础资料预检未通过')
    runtime = runtime or subprocess.run
    def call(method, config, receipt):
        from registered_page_owner import RegisteredPageOwner
        RegisteredPageOwner.before_child_dispatch(c['tab_id'])
        script = receipt.with_suffix('.js')
        text = '(async()=>{\n'+adapter_source+'\nreturn await '+method+'('+json.dumps(config,ensure_ascii=False)+');\n})()'
        with script.open('x',encoding='utf-8',newline='\n') as f:f.write(text)
        script.chmod(0o600)
        result = runtime([sys.executable,str(ROOT/'tools/edge_runtime.py'),str(script),'--output',str(receipt),
                          '--tab-id',c['tab_id'],'--operation-kind','write' if method.endswith('Save') else 'read','--quiet'])
        return result.returncode
    prepared_path = output.parent/'native-stage-prepare.json'
    method = 'reimbursement' + stage.title().replace('-','')
    if call(method + 'Prepare',c,prepared_path): return 1
    plan = json.loads(prepared_path.read_text()).get('result',{})
    validate_plan(c, plan)
    if c.get('noop_only'):
        if stage=='categories':
            same=all(all(next(r for r in plan['original']['categories']if r['group_key']==key)[field]==value for field,value in target.items())for key,target in plan['changes'].items())
        else:same=not plan['changes']and not any(b.get('selection_required')for b in plan.get('card_bindings',[]))and not any(b.get('resolve_required')for b in plan.get('corporate_bindings',[]))
        if not same:raise ValueError('仅核无变更生命周期；当前需要真实变更，未登记写入或派发保存')
    if digest(paths['form']) != c['form_sha256']: raise ValueError('预检期间本案输入漂移')
    verification = {'schema':SCHEMA,'stage':stage,'input':str(input_path),'input_sha256':digest(input_path),
                    'prepare_receipt':str(prepared_path),'prepare_sha256':digest(prepared_path),
                    'save_receipt':str(output),'form_sha256':c['form_sha256']}
    begin_write(paths,form,'step:'+stage,output.parent,verification)
    expected = {k:plan[k] for k in ['original','changes','definition_sha256'] + (
        ['teacher'] if stage == 'basic' else ['candidates'] if stage == 'funding' else ['bank_bindings','bank_check_flag']+(['card_bindings']if 'card_bindings'in plan else[])+(['corporate_bindings']if 'corporate_bindings'in plan else[]) if stage == 'payments' else ['scope'] if stage == 'notes' else ['slots'] if stage == 'pre-review' else [])}
    return call(method + 'Save',{**c,'expected_plan':expected},output)


def verify_remuneration_default(c,proof):
    from validate_config import money
    code=c['funding'][0]['code'];categories=proof.get('categories',[]);salary=proof.get('salary',{});rows=salary.get('rows',[])
    expected={k:(v['name'],money(v['amount']))for k,v in c['activity']['approved_people'].items()}
    observed={r['t.unino']:(r['t.name'],money(r['t.AMT'].replace(',','')))for r in rows}
    preview={r['id']:(r['name'],money(r['amount'])/100)for r in salary.get('preview_people',[])}
    if(c.get('system_mode')!='remuneration' or proof.get('source_binding')!=c.get('remuneration_native_source') or
       proof.get('kind')!='system_default_remuneration_funding' or proof.get('amounts')!=[] or
       proof.get('bill',{}).get('t.serial_no')!=c['serial'] or proof['bill'].get('t.bx_type')!='8' or proof['bill'].get('t.uni_prj_code')!=code or
       len(categories)!=1 or categories[0].get('group')!='学生-学生其他劳务' or categories[0].get('project')!=code or not categories[0].get('budget') or
       money(categories[0]['amount'].replace(',',''))!=money(c['expected_amount']) or
       len(rows)!=len(expected) or len(salary.get('preview_people',[]))!=len(expected) or observed!=expected or preview!=expected or
       any(r.get('t.serial_no')!=c['serial'] for r in rows) or sum((v[1]for v in expected.values()),money('0'))!=money(c['expected_amount'])):raise ValueError('薪酬默认经费须同单原生两侧逐人金额及预算完整闭合')
    for k,v in {'dd.state_ybx':'学生人员一般薪酬','dd.state':'学生','dd.abst':'学生其他劳务','dd.ff_startdate':c['activity']['period_start'],'dd.ff_enddate':c['activity']['period_end'],'dd.hastax':'T'}.items():
        if salary.get('original',{}).get(k,'').strip()!=v:raise ValueError('薪酬经费期间或性质变化')

def validate_plan(c, plan):
    stage = c.get('stage', 'basic')
    if stage=='payments'and any(p.get('mode')=='corporate_card'for p in c.get('payments',[]))and len(plan.get('card_bindings',[]))!=1:
        raise ValueError('公务卡须有本次完整交易查询及同单原绑定证明')
    if (stage not in STAGES or plan.get('ok') is not True or plan.get('complete') is not True or plan.get('action') != stage + '-prepare'
            or plan.get('business_transport') != 'native_http' or plan.get('save_dispatched') is not False
            or any(plan.get(k) != c[k] for k in ['case_id','serial','expected_userid'])
            or plan.get('definition_sha256') != c[contract_key(stage)]['definition_sha256']
            or plan.get('bill',{}).get('t.status') != '-99' or plan.get('bill',{}).get('t.lc_finish') != 'F'
            or not isinstance(plan.get('original'),dict) or not plan['original'] or not isinstance(plan.get('changes'),dict)):
        raise ValueError('须为本案同账号草稿的完整原生预检')
    if c.get('remuneration_native_source') and plan['original'].get('implicit_default'):verify_remuneration_default(c,plan['original']['implicit_default'])


def verify_ack(paths, previous, read, outcome):
    """完整比较保存目标和未改字段；未知保存不能凭未变化回读解除意图。"""
    from validate_config import money
    from finance_frozen_recovery import frozen_bytes, frozen_text
    v = previous['verification']
    stage = v.get('stage')
    if v.get('schema') != SCHEMA or stage not in STAGES or previous.get('operation') != 'step:' + stage:
        raise ValueError('未知固定阶段回读合同')
    c = json.loads(frozen_bytes(v['input'],v['input_sha256'],error='原阶段冻结证据变化'))
    plan = json.loads(frozen_bytes(v['prepare_receipt'],v['prepare_sha256'],error='原阶段冻结证据变化'))['result']
    if digest(paths['form']) != v['form_sha256']: raise ValueError('本案参数已变，不将旧保存标为当前完成')
    if c.get('adapter_sha256'):
        frozen_text(Path(v['input']).parent/'native-stage-adapter.js',c['adapter_sha256'],error='原阶段适配器源码快照变化')
    validate_plan(c,plan)
    if (any(previous.get(k) != c[k] for k in ['case_id','serial']) or c['form_sha256'] != v['form_sha256']
            or Path(v['save_receipt']).resolve() != (Path(previous['output_directory'])/'output.json').resolve()):
        raise ValueError('原意图与冻结输入或保存回执不同')
    r = read.get('result',{}); bill = r.get('bill',{})
    envelope = json.loads(Path(v['save_receipt']).read_text()); save = envelope.get('result',{})
    if read.get('original_save_recovery'):
        from finance_native_create import checked,sha
        recovered=checked(read['original_save_recovery']);binding=recovered.get('original_marker_recovery',{})
        if binding.get('path')!=str(Path(v['save_receipt']).resolve()) or binding.get('sha256')!=sha(v['save_receipt']) or binding.get('script_reexecuted')is not False:
            raise ValueError('阶段恢复未绑定原marker')
        if any(recovered.get(k)!=envelope.get(k)for k in ['script','source_sha256','tab_id','result_marker']):raise ValueError('阶段恢复身份漂移')
        if envelope.get('phase') == 'script_completed':
            if recovered != {**envelope,'original_marker_recovery':binding}:
                raise ValueError('原阶段已完成的回执不能被恢复结果替换')
        else:
            envelope=recovered;save=envelope.get('result',{})
    if (envelope.get('phase') != 'script_completed' or save.get('action') != stage + '-save'
            or any(save.get(k) != c[k] for k in ['case_id','serial','expected_userid'])):
        raise ValueError('原保存脚本尚未结束；先恢复原marker，不能边执行边解锁')
    if (not envelope.get('executed_at_utc') or not read.get('dispatch_intent_at_utc')
            or datetime.fromisoformat(read['dispatch_intent_at_utc']) <= datetime.fromisoformat(envelope['executed_at_utc'])):
        raise ValueError('独立回读须在原保存脚本结束后新派发')
    if c.get('noop_only')and save.get('save_dispatched')is not False:raise ValueError('无变更验收不接受实际保存派发，保留原意图核查')
    funding_confirmation=None
    if stage=='funding' and previous.get('funding_confirmation') and outcome=='saved':
        from finance_funding_confirmation import verify
        funding_confirmation=verify(previous,read)
        save={**save,'ok':True,'state':'saved_independent_readback_required'}
    if stage=='funding' and outcome=='needs_correction' and save.get('error')=='FUNDING_API_RESPONSE_CONTEXT':
        if previous.get('funding_confirmation'):
            from finance_funding_confirmation import verify
            funding_confirmation=verify(previous,read)
        return {**verify_funding_context_rejection(c,plan,envelope,read),**(funding_confirmation or {})}
    if (stage == 'funding' and outcome in {'not_applied','needs_correction'}
            and save.get('state') == 'saved_independent_readback_required'):
        verify_stage_save_source(c,plan,v,envelope)
        return verify_completed_empty_funding(c,plan,envelope,read,outcome)
    if stage=='categories':
        from finance_native_categories import verify_categories_ack
        return verify_categories_ack(c,plan,envelope,read,outcome)
    if stage in {'funding','expenses'}and plan['original'].get('implicit_default'):
        validate_plan(c,r)
        if(outcome=='not_applied'and save.get('ok')is False and save.get('save_dispatched')is False and save.get('system_write')is False and save.get('state')=='rejected_before_save'and not save.get('steps') and r['original']==plan['original'] and r['changes']==plan['changes']):
            return {'stage':stage,'outcome':outcome,'independent_http_readback':True,'native_default_verified':True,'save_requested':False,'rejected_before_dispatch':True}
        if(outcome!='saved'or save.get('save_dispatched')is not False or save.get('state')!='already_matches_readback_required'or r['original']!=plan['original']or r['changes']):raise ValueError('单经费默认分配须同原计划完整独立确认且未请求保存')
        return{'stage':stage,'outcome':outcome,'independent_http_readback':True,'native_default_verified':True,'save_requested':False}
    if stage=='funding' and r.get('action')=='funding-prepare' and r.get('original',{}).get('implicit_default'):
        validate_plan(c,r)
        reconciled_response=funding_unconfirmed_response(c,save)
        if(outcome!='saved'or not(save.get('ok')is True and save.get('state')=='saved_independent_readback_required'or reconciled_response)or save.get('save_dispatched')is not True
           or c.get('budget_allocation_mode')!='system_default_single_funding'or len(c['funding'])!=1
           or plan['changes']!={'projects':[c['funding'][0]['code']]}or r['changes']or not same_funding_candidates(plan['candidates'],r['candidates'])):raise ValueError('新选单经费须原保存成功及完整默认分配回读')
        proof=r['original']['implicit_default'];categories=proof.get('categories',[]);amounts=proof.get('amounts',[])
        code=c['funding'][0]['code']
        def native_money(value):return money(value.replace(',',''))
        if proof.get('kind')=='system_default_remuneration_funding':
            verify_remuneration_default(c,proof)
            return{'stage':'funding','outcome':outcome,'independent_http_readback':True,'native_default_verified':True,'save_requested':True,'selected_projects':[code],'allocation_stage_required':False,'remuneration_people_verified':True}
        if proof.get('kind')=='system_default_domestic_funding':
            from finance_domestic_allowance import funding_context
            source=funding_context(json.loads(paths['invoices'].read_text()),json.loads(paths['form'].read_text()))
            components=source['components'];allowance_rows=[r for r in categories if r['group']in components];invoice_rows=[r for r in categories if r['group']not in components]
            if proof.get('source_binding')!=source['binding']or proof.get('components')!=components or len(allowance_rows)!=2 or {r['group']for r in allowance_rows}!=set(components)or len(invoice_rows)!=len(amounts)or proof.get('bill',{}).get('t.serial_no')!=c['serial']or proof['bill'].get('t.uni_prj_code')!=code or any(r.get('project')!=code or not r.get('budget')for r in categories)or sum((native_money(r['amount'])for r in categories),money('0'))!=money(c['expected_amount'])or any(native_money(r['amount'])!=money(components[r['group']])for r in allowance_rows)or sum((native_money(r['amount'])for r in invoice_rows),money('0'))!=money(source['invoice_amount']):raise ValueError('有票差旅经费须原票加逐人补助的完整同单分项')
            for row in invoice_rows:
                hits=[e for e in amounts if e.get('group')==row['group']and e.get('subject')==row['subject']and e['parameters'].split('&')[2]==row['group_key']]
                if len(hits)!=1 or native_money(hits[0]['amount'])!=native_money(row['amount']):raise ValueError('有票差旅默认经费的逐票分组金额不同')
            return{'stage':'funding','outcome':outcome,'independent_http_readback':True,'native_default_verified':True,'save_requested':True,'selected_projects':[code],'allocation_stage_required':False,'domestic_components_verified':True,'unconfirmed_response_reconciled':reconciled_response}
        if proof.get('kind')=='system_default_allowance_funding':
            from finance_allowance import funding_context
            source=funding_context(json.loads(paths['invoices'].read_text()),json.loads(paths['form'].read_text()))
            if proof.get('source_binding')!=source['binding']or len(categories)!=2 or proof.get('bill',{}).get('t.uni_prj_code')!=code or proof['bill'].get('t.serial_no')!=c['serial']:raise ValueError('补助默认经费须同单原生分项及原创建来源')
            components={'国内出差伙食补贴':sum((native_money(g['values']['hsbt'])for g in source['prepared']['groups']),money('0')),'国内出差交通补贴':sum((native_money(g['values']['jtbt'])for g in source['prepared']['groups']),money('0'))}
            if {row['group']for row in categories}!=set(components)or any(row.get('project')!=code or not row.get('budget')or native_money(row['amount'])!=components[row['group']]for row in categories)or sum(components.values(),money('0'))!=money(c['expected_amount']):raise ValueError('补助经费伙食和交通逐项金额不闭合')
            return{'stage':'funding','outcome':outcome,'independent_http_readback':True,'native_default_verified':True,'save_requested':True,'selected_projects':[code],'allocation_stage_required':False,'allowance_components_verified':True}
        if(not categories or len(categories)!=len(amounts)or proof.get('kind')!='system_default_single_funding'
           or proof.get('bill',{}).get('t.serial_no')!=c['serial']or proof['bill'].get('t.uni_prj_code')!=code
           or any(row.get('project')!=code or not row.get('budget')for row in categories)
           or sum((native_money(row['amount'])for row in categories),money('0'))!=money(c['expected_amount'])):raise ValueError('新选经费默认分配未闭合')
        for row in categories:
            matches=[e for e in amounts if e.get('group')==row['group']and e.get('subject')==row['subject']and e['parameters'].split('&')[2]==row['group_key']]
            if len(matches)!=1 or native_money(matches[0]['amount'])!=native_money(row['amount']):raise ValueError('经费默认分配逐组金额不符')
        return{'stage':'funding','outcome':outcome,'independent_http_readback':True,'native_default_verified':True,'save_requested':True,'selected_projects':[code],'allocation_stage_required':False,**({'original_response_error':save['error'],'unconfirmed_response_reconciled':True} if reconciled_response else {}),**(funding_confirmation or {})}
    amount = bill.get('t.total_amt')
    if (read.get('phase') != 'script_completed' or r.get('ok') is not True or r.get('complete') is not True
            or r.get('business_transport') != 'native_http' or r.get('action') != 'bill-read' or r.get('domain') != READ_DOMAINS[stage]
            or r.get('system_write') is not False or any(r.get(k) != c[k] for k in ['case_id','serial','expected_userid'])
            or bill.get('t.serial_no') != c['serial'] or not str(bill.get('t.REQ_INFO','')).startswith(c['expected_userid']+'-')
            or not isinstance(amount,str) or not re.fullmatch(r'(?:\d+|[1-9]\d{0,2}(?:,\d{3})+)(?:\.\d{1,2})?',amount)
            or money(amount.replace(',','')) != money(c['expected_amount'])):
        raise ValueError('须为本案保存后的完整独立HTTP基本信息回读')
    if stage=='payments'and outcome=='saved'and any(b.get('selection_required')for b in plan.get('card_bindings',[])):
        plan=verify_card_binding_plan(c,plan,save)
    if stage=='payments'and outcome=='saved'and any(b.get('resolve_required')for b in plan.get('corporate_bindings',[])):
        plan=verify_corporate_binding_plan(plan,save)
    target = plan['original'] if stage == 'funding' else {**plan['original'], **plan['changes']} if stage in {'basic','payments','notes'} else {
        key:{**row, **plan['changes'].get(key,{})} for key,row in plan['original'].items()}
    if stage=='payments'and outcome=='needs_correction':
        return verify_partial_personal_payment(c,save,target,r,plan)
    identity_repair=None
    if outcome=='needs_correction'and stage=='basic':
        if(save.get('ok')is not True or save.get('save_dispatched')is not True or target.get('t.real_sno')!=c['expected_userid']or
           not plan.get('bill',{}).get('t.REQ_INFO','').startswith(c['expected_userid']+'-')or not target.get('t.real_sname')or target['t.real_sname']==c['expected_userid']):raise ValueError('非本工具已证明的辅助姓名误传，不自动修复身份')
        identity_repair={'original_id':target['t.real_sno'],'original_name':target['t.real_sname'],'observed_id':target['t.real_sname']}
        target={**target,'t.real_sno':target['t.real_sname']}
    if outcome == 'not_applied':
        rejected_before=save.get('save_dispatched') is False and save.get('state')=='rejected_before_save'
        # A completed native HTTP response may be a previously unmodelled
        # validation message. This is distinct from a transport timeout: the
        # frozen BasicSave code reaches this parser only after awaiting POST.
        # Release only after every original field is independently unchanged.
        unparsed_basic=completed_unparsed_basic(c,plan,save,(Path(v['input']).parent/'native-stage-adapter.js').read_text())
        unparsed_payments=completed_unparsed_payments(c,plan,save,(Path(v['input']).parent/'native-stage-adapter.js').read_text())
        context_only=completed_draft_context_only(c,plan,save,(Path(v['input']).parent/'native-stage-adapter.js').read_text())
        initialized_rejected=completed_initialized_payment_rejection(c,plan,save)
        payment_model_only=completed_payment_model_only(c,plan,save)
        accepted_payments=completed_accepted_payments(c,plan,save)
        corporate_identity_only=completed_corporate_identity_only(c,plan,save,(Path(v['input']).parent/'native-stage-adapter.js').read_text())
        validation_rejected=completed_payment_validation_rejection(c,plan,save)
        if unparsed_payments or context_only or initialized_rejected or payment_model_only or accepted_payments or corporate_identity_only or validation_rejected:
            # 核原保存脚本的确切源码与冻结参数，不以单个error标签解锁。
            keys=['original','changes','definition_sha256','bank_bindings','bank_check_flag']
            keys += [k for k in ['card_bindings','corporate_bindings']if k in plan]
            config={**c,'expected_plan':{k:plan[k]for k in keys}}
            expected='(async()=>{\n'+(Path(v['input']).parent/'native-stage-adapter.js').read_text()+'\nreturn await reimbursementPaymentsSave('+json.dumps(config,ensure_ascii=False)+');\n})()'
            script=Path(envelope.get('script',''))
            if not script.is_file() or digest(script)!=envelope.get('source_sha256') or script.read_text()!=expected:
                raise ValueError('支付已完成响应核对必须绑定原保存源码和冻结参数')
        completed_basic=(stage=='basic'and save.get('ok')is True and save.get('complete')is True
                         and save.get('state')=='saved_independent_readback_required'and save.get('save_dispatched')is True
                         and bool(save.get('requests'))and all(row.get('status')in {'received','reused'}for row in save['requests']))
        if (envelope.get('phase') != 'script_completed' or save.get('action') != stage + '-save'
                or not (rejected_before or unparsed_basic or completed_basic or unparsed_payments or context_only or initialized_rejected or payment_model_only or accepted_payments or corporate_identity_only or validation_rejected)
                or any(save.get(k) != c[k] for k in ['case_id','serial','expected_userid'])):
            raise ValueError('未证明原保存派发前拒绝，不能释放未知意图')
        target = plan['original']
        if accepted_payments:
            # 首次初始化可能产生学校的0元只读占位行；不把它算作实际转账。
            from copy import deepcopy
            target=deepcopy(target)
            personal=[s.get('rows')for s in r.get('sections',[])if s.get('funcno')=='22'and s.get('kind')=='form']
            prior=target.get('22',[])
            if (len(personal)==1 and len(personal[0])==1 and len(prior)==1
                    and prior[0].get('SNO')==c['expected_userid']and prior[0].get('SNAME')
                    and prior[0].get('AMOUNT')=='0.00'
                    and all(v in ('',None)for v in personal[0][0].values())):
                target['22']=[{key:''for key in prior[0]}]
            corporate=[s.get('rows')for s in r.get('sections',[])if s.get('funcno')=='24'and s.get('kind')=='form']
            prior_corporate=target.get('24',[])
            if (len(corporate)==1 and len(corporate[0])==1 and prior_corporate
                    and all(row.get('AMOUNT')=='0.00'for row in prior_corporate)
                    and all(v in ('',None)for v in corporate[0][0].values())):
                target['24']=[{key:''for key in prior_corporate[0]}]
            rows=[s.get('rows')for s in r.get('sections',[])if s.get('funcno')=='994'and s.get('kind')=='form']
            if (len(rows)==1 and len(rows[0])==1 and target.get('994')
                    and len(target['994'])==1 and all(v==''for v in target['994'][0].values())
                    and rows[0][0]=={'ZR_PROJ':'','TRANSFER':'转其他费用','AMOUNT':'0.00','PROJ_NAME':'','REMARK':'','READONLY':'T'}):
                target['994'][0].update(TRANSFER='转其他费用',AMOUNT='0.00')
    elif outcome=='staged'and stage=='basic'and c.get('protected_file_count_repair'):
        if(save.get('ok')is not True or save.get('state')!='saved_independent_readback_required'
           or plan['changes'].get('t.file_num')!=c['protected_file_count_repair']['original_count']):raise ValueError('附件数量修复部分保存须原明确成功回执')
        # The school may keep its computed count while saving all user fields.
        # This is a partial acknowledgement, never a claimed full save.
        target['t.file_num']=plan['original']['t.file_num']
    elif outcome != 'saved'and identity_repair is None: raise ValueError('原生阶段仅支持完整saved、明确未生效或已定位身份联动修复')
    if stage == 'funding':
        return verify_funding(c, r, plan, outcome)
    if stage == 'payments':
        return {**verify_payments(target, r, plan, outcome),
                **({'completed_response_original_unchanged':True,'original_save_dispatched':True,
                    'transport_timeout':False}if outcome=='not_applied'and unparsed_payments else{}),
                **({'native_draft_context_only':True,'payment_save_dispatched':False,
                    'server_context_initialization_preserved':True}if outcome=='not_applied'and context_only else{}),
                **({'native_initialized_payment_rejected':True,'payment_save_dispatched':True,
                    'explicit_error_preserved':save['save_response']['text']}if outcome=='not_applied'and initialized_rejected else{}),
                **({'native_payment_model_only':True,'payment_save_dispatched':False,
                    'model_initialization_response_preserved':True}if outcome=='not_applied'and payment_model_only else{}),
                **({'native_corporate_identity_only':True,'payment_save_dispatched':False,
                    'identity_procedure_dispatched':True}if outcome=='not_applied'and corporate_identity_only else{})}
    if stage == 'expenses':
        return verify_expenses(target, r, plan, outcome)
    if stage == 'pre-review':
        return verify_pre_review(target, r, plan, outcome)
    if stage=='notes'and(r.get('notes_xtype')or'33&33')!=(c.get('notes_xtype')or'33&33'):raise ValueError('说明回读须为同一特殊事项')
    rows = [s['rows'] for s in r.get('sections',[]) if s.get('funcno') == ('76' if stage == 'notes' else '60') and s.get('kind') == 'form']
    if len(rows) != 1 or len(rows[0]) != 1: raise ValueError('原生基本信息回读不唯一')
    actual = rows[0][0]
    for field,value in target.items():
        key = field.removeprefix('t.').upper()
        if key not in actual or ('' if actual[key] is None else actual[key]) != value:
            raise ValueError('保存目标或未改字段不一致：'+field)
    return {'stage':stage,'verified_fields':len(target),'changed_fields':list(plan['changes']),
            'independent_http_readback':True,'outcome':outcome,
            **({'identity_repair':identity_repair}if identity_repair else{}),
            'completed_response_original_unchanged':outcome=='not_applied'and completed_unparsed_basic(c,plan,save,(Path(v['input']).parent/'native-stage-adapter.js').read_text())}


def verify_partial_personal_payment(c,save,target,read,plan):
    from copy import deepcopy
    from validate_config import money
    if(c.get('bound_procedures')is not True or save.get('ok')is not True or save.get('save_dispatched')is not True
       or save.get('state')!='saved_independent_readback_required'or len(target.get('22',[]))<2
       or any(p.get('mode')!='bank_transfer'for p in c['payments'])):raise ValueError('仅核已明确结束的个人多行原保存')
    first=target['22'][0];partial=deepcopy(target);partial['22']=[first]
    partial['19'][0]['YT_AMT']=format(money(first['AMOUNT']),'.2f')
    partial['19'][0]['WT_AMT']=format(money(c['expected_amount'])-money(first['AMOUNT']),'.2f')
    verified=verify_payments(partial,read,plan,'saved')
    return {**verified,'outcome':'needs_correction','partial_payment_save':True,'full_save_verified':False,'repair_required':True,'confirmed_recipient':first['SNO']}

def completed_unparsed_basic(c,plan,save,adapter_source):
    if(c.get('stage')!='basic'or save.get('save_dispatched')is not True or save.get('state')!='unknown_save_readback_required'
       or save.get('error')!='NATIVE_PROTOCOL_RESPONSE_UNKNOWN'or not isinstance(save.get('prepared'),dict)
       or any(save['prepared'].get(k)!=plan.get(k)for k in ['original','changes','teacher','definition_sha256'])):return False
    return(save['prepared'].get('ok')is True and save['prepared'].get('action')=='basic-prepare'
           and "const raw = await built.http.post('commonUpdate_responseButtonEvent.action',"in adapter_source
           and 'const response = ReimbursementNativeProtocol.response(raw, []);'in adapter_source)


def completed_corporate_identity_only(c,plan,save,adapter_source):
    """只确认原关联过程已结束而支付保存尚未派发；完整字段仍由verify_payments核。"""
    planned=[b for b in plan.get('corporate_bindings',[])if b.get('resolve_required')]
    if(c.get('stage')!='payments' or len(planned)!=1 or plan.get('card_bindings')!=[]
       or save.get('ok')is not False or save.get('complete')is not False
       or save.get('error')!='CORPORATE_API_NATIVE_TAXPAYER_UNAVAILABLE'
       or save.get('state')!='unknown_save_readback_required'
       or save.get('save_dispatched')is not True or save.get('system_write')is not True
       or save.get('save_response')is not None or save.get('card_selection')is not None
       or save.get('draft_initialization')!=[] or save.get('payment_initialization')!=[]
       or save.get('corporate_resolution')!=[{**planned[0],'state':'dispatched'}]):return False
    prepared=save.get('prepared',{})
    keys=['original','changes','definition_sha256','bank_bindings','bank_check_flag','card_bindings','corporate_bindings']
    if prepared.get('ok')is not True or prepared.get('complete')is not True or any(prepared.get(k)!=plan.get(k)for k in keys):return False
    requests=save.get('requests',[]);prior=prepared.get('requests',[])
    if(not prior or len(requests)!=len(prior)+1 or requests[:-1]!=prior
       or requests[-1].get('endpoint')!='common_callProc.action'
       or any(r.get('status')not in {'received','reused'}for r in requests)
       or any(r.get('endpoint')in {'common_callProc.action','commonUpdate_responseButtonEvent.action','bankCheck_BankCheckDtl.action'}for r in prior)):return False
    guard="if(!/^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$/.test(ordinal||'')||ordinal==='0')throw Error('CORPORATE_API_NATIVE_TAXPAYER_UNAVAILABLE');"
    loop="for(const binding of prepared.corporate_bindings.filter(b=>b.resolve_required)){"
    return (guard in adapter_source and loop in adapter_source and 'if(built.draftEntry){'in adapter_source
            and adapter_source.index(loop)<adapter_source.index('if(built.draftEntry){')
            and 'Object.assign(proof,await reimbursementCorporateResolve(c,built,binding,()=>{dispatched=true;proof.state=\'dispatched\'}));'in adapter_source)


# 学校检查函数在保存过程之前返回的明确校验提示；检查未通过时保存过程不执行。
# 只接受原文以下列提示开头、单次按钮请求且为最后一个请求的情形，仍须独立回读逐栏等于原值。
PAYMENT_VALIDATION_REJECTIONS=('汇款-银行账号必须为纯数字',)


def completed_payment_validation_rejection(c,plan,save):
    response=save.get('save_response')
    if(c.get('stage')!='payments'or save.get('ok')is not False or save.get('complete')is not False
       or save.get('save_dispatched')is not True or save.get('state')!='unknown_save_readback_required'
       or save.get('error')!='NATIVE_PROTOCOL_RESPONSE_UNKNOWN'or not isinstance(save.get('prepared'),dict)
       or not isinstance(response,dict)or response.get('received')is not True or response.get('type')!='string'
       or not isinstance(response.get('text'),str)or len(response['text'])>500
       or not response['text'].strip().startswith(PAYMENT_VALIDATION_REJECTIONS)
       or save.get('card_selection')or save.get('corporate_resolution')):
        return False
    if any(save['prepared'].get(k)!=plan.get(k)for k in ['original','changes','bank_bindings','bank_check_flag','definition_sha256']):return False
    traces=save.get('requests',[])
    writes=[t for t in traces if t.get('endpoint')=='commonUpdate_responseButtonEvent.action']
    steps=save.get('draft_initialization')or[]
    # 已有草稿须先经学校“修改”入口检查及两步上下文初始化（与已登记的初始化拒绝分支同形）；
    # 此时多一次入口按钮请求，最后一次才是保存，不接受银行核验或其他写入口。
    draft_ready=(bool(c.get('draft_context_contract'))and len(steps)==2
        and [x.get('procedure_index')for x in steps]==[0,1]and all(x.get('state')=='accepted'for x in steps))
    allowed={'loadDefinition.action','commonQuery_doQuery.action','common_bindSQLDataBackend.action','commonQuery_autoComplete_f.action','commonUpdate_responseButtonEvent.action'}
    if draft_ready:allowed|={'common_callProc.action'}
    return(bool(traces)and len(writes)==(2 if draft_ready else 1)and traces[-1]==writes[-1]
        and all(t.get('status')=='received'and t.get('endpoint')in allowed for t in traces))


def completed_unparsed_payments(c,plan,save,adapter_source):
    """只接已完成同步POST、解析阶段失败的旧个人批量响应；回读仍须逐栏全等。"""
    if(c.get('stage')!='payments' or c.get('bound_procedures')is not True
       or not c.get('payments') or any(p.get('mode')!='bank_transfer'for p in c['payments'])
       or plan.get('bank_check_flag')!='F' or len(plan.get('bank_bindings',[]))<2
       or plan.get('card_bindings') or plan.get('corporate_bindings')
       or set(plan.get('changes',{}))!={'19','22'}
       or save.get('ok')is not False or save.get('complete')is not False
       or save.get('save_dispatched')is not True or save.get('system_write')is not True
       or save.get('state')!='unknown_save_readback_required'
       or save.get('error')!='NATIVE_PROTOCOL_RESPONSE_UNKNOWN' or save.get('card_selection')
       or save.get('corporate_resolution') or save.get('draft_initialization') or not isinstance(save.get('prepared'),dict)):
        return False
    if any(save['prepared'].get(k)!=plan.get(k)for k in ['original','changes','bank_bindings','card_bindings','corporate_bindings','bank_check_flag','definition_sha256']):return False
    traces=save.get('requests',[])
    writes=[t for t in traces if t.get('endpoint')=='commonUpdate_responseButtonEvent.action']
    allowed={'loadDefinition.action','commonQuery_doQuery.action','common_bindSQLDataBackend.action','commonQuery_autoComplete_f.action','commonUpdate_responseButtonEvent.action'}
    if(not traces or len(writes)!=1 or traces[-1]!=writes[0]
       or any(t.get('status')!='received' or t.get('endpoint')not in allowed for t in traces)):
        return False
    # 原冻结适配器证明此分支已await同步按钮POST后才进入响应解析；
    # 不接受HTTP超时、银行检查、新身份绑定或只在前台看见原值。
    return ("const multiBank=prepared.bank_bindings.length>1;"in adapter_source
        and "const raw=c.bound_procedures&&!multiBank?await ReimbursementNativeProtocol.boundCall"in adapter_source
        and any(fragment in adapter_source for fragment in [
            "await built.http.post('commonUpdate_responseButtonEvent.action',{cmd:command,projid:'WF_YBX',userContext:JSON.stringify(context),async:false},'text')",
            "await built.http.post('commonUpdate_responseButtonEvent.action',{cmd:command,projid:'WF_YBX',userData:JSON.stringify(context),userContext:JSON.stringify(context),async:false},'text')",
            "await built.http.post('commonUpdate_responseButtonEvent.action',{cmd:command,projid:'WF_YBX',userData:JSON.stringify(buttonContext),userContext:JSON.stringify(buttonContext),async:false},'text')"])
        and 'if(!ReimbursementNativeProtocol.response(raw,[]).accepted)'in adapter_source)


def completed_accepted_payments(c,plan,save):
    """只解已完整结束的个人支付请求；调用者仍须逐栏证明原资金和人员未变。"""
    traces=save.get('requests',[]);response=save.get('save_response',{})or{}
    buttons=[i for i,t in enumerate(traces)if t.get('endpoint')=='commonUpdate_responseButtonEvent.action']
    steps=save.get('draft_initialization',[])
    checked_draft=(bool(c.get('draft_context_contract'))and len(steps)==2
        and [s.get('procedure_index')for s in steps]==[0,1]and all(s.get('state')=='accepted'for s in steps)
        and len(buttons)==2 and any(t.get('endpoint')=='common_callProc.action'for t in traces[buttons[0]+1:buttons[-1]]))
    return bool(c.get('stage')=='payments'and c.get('bound_procedures')is True
        and c.get('payments')and all(p.get('mode')=='bank_transfer'for p in c['payments'])
        and plan.get('bank_check_flag')=='F'and not plan.get('card_bindings')and not plan.get('corporate_bindings')
        and not save.get('card_selection')and not save.get('corporate_resolution')
        and save.get('ok')is True and save.get('complete')is True
        and save.get('save_dispatched')is True and save.get('system_write')is True
        and save.get('state')=='saved_independent_readback_required'
        and response=={'received':True,'type':'string','text':'pass'}
        and traces and traces[-1].get('endpoint')=='commonUpdate_responseButtonEvent.action'
        and (len(buttons)==1 and not steps or checked_draft)
        and all(t.get('status')in {'received','reused'}and t.get('endpoint')in {
            'loadDefinition.action','commonQuery_doQuery.action','common_bindSQLDataBackend.action',
            'commonQuery_autoComplete_f.action','common_callProc.action','commonUpdate_responseButtonEvent.action'}for t in traces)
        and all(save.get(k)==plan.get(k)for k in ['original','changes','bank_bindings','card_bindings','corporate_bindings','bank_check_flag','definition_sha256']))


def completed_draft_context_only(c,plan,save,adapter_source):
    """已收到固定修改入口响应，但在本地校验处结束，尚未派发支付保存。"""
    if(c.get('stage')!='payments' or not c.get('draft_context_contract')
       or save.get('error')!='PAYMENTS_API_DRAFT_CONTEXT_KEYS' or save.get('ok')is not False
       or save.get('state')!='unknown_save_readback_required' or save.get('save_response')is not None
       or save.get('card_selection') or save.get('corporate_resolution')
       or plan.get('bank_check_flag')!='F' or any(p.get('mode')!='bank_transfer'for p in c['payments'])
       or not isinstance(save.get('prepared'),dict)
       or any(save['prepared'].get(k)!=plan.get(k)for k in ['original','changes','bank_bindings','bank_check_flag','definition_sha256'])):return False
    steps=save.get('draft_initialization',[]);traces=save.get('requests',[])
    expected='passlocal(0-erp_type:;0-vue_flag:N;0-update_lc_count:;0-need_turor:N;61-new_serialno:'+c['serial']+';0-g0Serialno:'+c['serial']+';61-lc_unikey:;pass)'
    second='passlocal(0-YBX_WF_NAME:YBX_LC              ;0-update_lc_count:0;101-t.project_id:;101-t.business_id:;101-t.wf_name:;101-t.uni_key:; 101-t.node_id:;101-t.BASETABLE_KEY:;101-t.serial_no:;)'
    first_only=len(steps)==1 and steps[0].get('state')=='dispatched'
    second_only=(len(steps)==2 and steps[0].get('state')=='accepted' and steps[1].get('procedure_index')==1
                 and steps[1].get('state')=='dispatched' and steps[1].get('response')==second)
    if(not(first_only or second_only) or steps[0].get('procedure_index')!=0
       or steps[0].get('response')!=expected or not traces or traces[-1].get('endpoint')!='common_callProc.action'
       or sum(t.get('endpoint')=='common_callProc.action'for t in traces)!=len(steps)
       or any(t.get('status')!='received' or t.get('endpoint')in {'bankCheck_BankCheckDtl.action'}for t in traces)):
        return False
    return ("throw Error('PAYMENTS_API_DRAFT_CONTEXT_KEYS');"in adapter_source
            and "proof.response=raw;"in adapter_source and "saveResponse={received:true"in adapter_source)


def completed_initialized_payment_rejection(c,plan,save):
    """原单初始化已明确结束、保存同步明确拒绝；仍要求全支付栏原值回读。"""
    response=save.get('save_response')or{};text=response.get('text');steps=save.get('draft_initialization',[])
    traces=save.get('requests',[])
    payment_steps=save.get('payment_initialization',[])
    draft_ready=(bool(c.get('draft_context_contract')) and len(steps)==2
        and [s.get('procedure_index')for s in steps]==[0,1] and all(s.get('state')=='accepted'for s in steps))
    contract=stage_contract('payments')
    payment_ready=(not steps and c.get('payments_contract',{}).get('before_load_procs')==contract.get('before_load_procs')
        and len(payment_steps)==1 and payment_steps[0].get('procedure_index')==0
        and payment_steps[0].get('state')=='accepted'
        and hashlib.sha256(str(payment_steps[0].get('response','')).encode()).hexdigest()==contract.get('before_load_empty_loan_reply_sha256'))
    return bool(c.get('stage')=='payments'and (draft_ready or payment_ready)and plan.get('bank_check_flag')=='F'
        and all(p.get('mode')=='bank_transfer'for p in c.get('payments',[]))
        and save.get('ok')is False and save.get('save_dispatched')is True
        and save.get('error')=='NATIVE_PROTOCOL_RESPONSE_UNKNOWN' and response.get('received')is True
        and isinstance(text,str)and re.fullmatch(r'ERROR:待报销金额[0-9.]+已在其他页面被修改为[0-9.]+，请返回刷新页面@',text)
        and not save.get('card_selection')and not save.get('corporate_resolution')
        and bool(traces)and traces[-1].get('endpoint')=='commonUpdate_responseButtonEvent.action'
        and all(t.get('status')=='received'and t.get('endpoint')!='bankCheck_BankCheckDtl.action'for t in traces)
        and isinstance(save.get('prepared'),dict)
        and all(save['prepared'].get(k)==plan.get(k)for k in ['original','changes','bank_bindings','bank_check_flag','definition_sha256']))


def completed_payment_model_only(c,plan,save):
    from hashlib import sha256
    steps=save.get('payment_initialization',[]);traces=save.get('requests',[]);contract=stage_contract('payments')
    return bool(c.get('stage')=='payments'and save.get('ok')is False and save.get('error')=='PAYMENTS_API_BEFORE_LOAD_KEYS'
        and save.get('save_response')is None and not save.get('draft_initialization')and not save.get('card_selection')and not save.get('corporate_resolution')
        and c.get('payments_contract',{}).get('before_load_procs')==contract.get('before_load_procs')
        and len(steps)==1 and steps[0].get('procedure_index')==0 and steps[0].get('state')=='dispatched'
        and isinstance(steps[0].get('response'),str)and sha256(steps[0]['response'].encode()).hexdigest()==contract.get('before_load_empty_loan_reply_sha256')
        and plan.get('bank_check_flag')=='F'and all(p.get('mode')=='bank_transfer'for p in c.get('payments',[]))
        and bool(traces)and traces[-1].get('endpoint')=='common_callProc.action'
        and sum(t.get('endpoint')=='common_callProc.action'for t in traces)==1
        and all(t.get('status')=='received'and t.get('endpoint')not in {'bankCheck_BankCheckDtl.action','commonUpdate_responseButtonEvent.action'}for t in traces)
        and isinstance(save.get('prepared'),dict)
        and all(save['prepared'].get(k)==plan.get(k)for k in ['original','changes','bank_bindings','bank_check_flag','definition_sha256']))


def same_funding_candidates(before,after):
    if len(before)!=len(after):return False
    for old,new in zip(before,after):
        if old==new:continue
        if(not old.get('external')or new.get('external')or old.get('code')!=new.get('code')or
           old.get('target',{}).get('t.proj_code')!=new.get('code')or old['target'].get('t.charge_sname')!=new.get('owners')or
           not isinstance(new.get('grant_id'),str)):return False
    return True


def verify_pre_review(target, read, plan, outcome):
    if read.get('workflow_parameters') != plan['slots']:
        raise ValueError('预审槽身份或原生流程参数发生变化')
    actual = {}
    for section in read.get('sections',[]):
        slot=section.get('slot',{})
        if (section.get('funcno')!='1297' or section.get('kind')!='form' or len(section.get('rows',[]))!=1
                or str(slot.get('index')) in actual or slot not in plan['slots']):
            raise ValueError('预审完整回读缺槽、重复或身份不符')
        actual[str(slot['index'])]={k:v or '' for k,v in section['rows'][0].items()}
    # 1099/QT单选的绑定SQL回传四种输入方式的同一工号；
    # LC_APPROVER两列可为空，姓名保存在原生PARAM_KEY3工号/姓名中。
    # 只接受已冻结人员的完整别名组，其余槽和字段仍逐项比较。
    if outcome=='saved' and actual != target:
        from copy import deepcopy
        normalized=deepcopy(target)
        for index,change in plan['changes'].items():
            index=str(index);slot=next((s for s in plan['slots']if str(s['index'])==index),{})
            person=change.get('LC_APPROVER');name=change.get('LC_APPROVER_NAME')
            if(slot.get('source_table')!='QT' or slot.get('multi_choice')!='N'
               or not person or not name or change.get('PARAM_KEY3')!=person+'/'+name):continue
            row=normalized[index]
            if not all(k in row for k in ['PARAM_KEY','PARAM_KEY2','PARAM_KEY3','PARAM_KEY4']):continue
            row.update(PARAM_KEY=person,PARAM_KEY2=person,PARAM_KEY4=person,LC_APPROVER='',LC_APPROVER_NAME='')
        if actual==normalized:
            target=normalized
    if actual != target:
        raise ValueError('预审人员、显示姓名或未修改参数未完整匹配')
    return {'stage':'pre-review','verified_slots':len(actual),'changed_slots':list(plan['changes']),
            'independent_http_readback':True,'outcome':outcome}


def verify_corporate_binding_plan(plan,save):
    """只接纳原公司/账户/开户行的原生关联标识；其余目标仍由原冻结计划决定。"""
    from copy import deepcopy
    planned=[b for b in plan.get('corporate_bindings',[])if b.get('resolve_required')];proofs=save.get('corporate_resolution',[])
    if not planned or not isinstance(proofs,list) or len(proofs)!=len(planned):raise ValueError('缺完整原生对公身份关联结果')
    if len({p.get('row_index') for p in proofs})!=len(proofs):raise ValueError('对公身份关联行重复')
    result=deepcopy(plan);rows=result['changes'].get('24')
    for wanted in planned:
        matched=[p for p in proofs if p.get('row_index')==wanted['row_index']]
        if len(matched)!=1:raise ValueError('对公身份关联行缺失')
        proof=matched[0];ordinal=proof.get('taxpayer_ord')
        exempt=(ordinal=='' and wanted.get('non_taxpayer_reference',{}).get('schema')=='ustc-paid-non-taxpayer-reference-v1'
                and proof.get('non_taxpayer_reference')==wanted['non_taxpayer_reference'])
        if(proof.get('state')!='accepted'or any(proof.get(k)!=wanted[k]for k in ['row_index','name','account','bank_name'])or
           not exempt and (not isinstance(ordinal,str)or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}',ordinal)or ordinal=='0')):raise ValueError('对公身份关联未核实或属于其他收款人')
        index=wanted['row_index']
        if(type(index)is not int or not isinstance(rows,list)or not 0<=index<len(rows)or rows[index].get('TAXPAYER_ORD')):raise ValueError('新对公关联不是原空白目标')
        row=rows[index]
        if any(row.get(k)!=wanted[f]for k,f in [('BANKSNAME','name'),('BANKACNT','account'),('BANKNAME','bank_name')]):raise ValueError('对公冻结目标字段改变')
        row['TAXPAYER_ORD']=ordinal
    return result


def verify_card_binding_plan(config,before,save):
    """新消费绑定的服务端行序号只从同一执行链的完整再读取用。"""
    from validate_config import money
    wanted=[b for b in before.get('card_bindings',[])if b.get('selection_required')]
    proof=save.get('card_selection')or{};after=proof.get('post_binding_plan')
    if len(wanted)!=1 or proof.get('state')!='accepted'or not isinstance(after,dict):raise ValueError('缺原新消费选择成功及完整绑定回读')
    binding=wanted[0]
    if proof.get('transaction')!=binding['transaction']or money(proof.get('selected_amount','-1'))!=money(binding['selected_amount']):raise ValueError('选择了其他公务卡消费或金额')
    validate_plan(config,after)
    if any(b.get('selection_required')for b in after.get('card_bindings',[]))or len(after.get('card_bindings',[]))!=1 or after['card_bindings'][0]['transaction']!=binding['transaction']:raise ValueError('新公务卡绑定未核实')
    for key,rows in before['original'].items():
        if key not in {'19','285'}and after['original'].get(key)!=rows:raise ValueError('新公务卡选择改变其他支付方式')
    head=before['original']['19'][0];new=after['original']['19'][0]
    if head.keys()!=new.keys()or any(head[k]!=new[k]for k in head if k not in {'YT_AMT','WT_AMT'}):raise ValueError('新公务卡选择改变未计划汇总字段')
    rows=[r for r in after['original']['285']if r.get('GWK_SEQ_NO')or r.get('GWK_BANKACNT')]
    if(len(rows)!=1 or rows[0].get('GWK_SEQ_NO')!=binding['transaction']['t.seq_no']or
       rows[0].get('GWK_BANKACNT')!=binding['transaction']['t.account']or money(rows[0].get('AMOUNT','-1'))!=money(binding['selected_amount'])):raise ValueError('新公务卡独立绑定身份或实报金额不符')
    return after


def verify_expenses(target, read, plan, outcome):
    from validate_config import money
    sections = [s for s in read.get('sections',[]) if s.get('funcno') == '307' and s.get('kind') == 'grid']
    if len(sections) != 1 or sections[0].get('complete') is not True:
        raise ValueError('须完整预算树独立回读')
    actual = {}
    for row in sections[0]['rows']:
        key = row.get('t.ord')
        if not key or key in actual: raise ValueError('预算节点缺身份或重复')
        actual[key] = row
    if actual.keys() != target.keys(): raise ValueError('预算节点集合改变')
    for key, row in target.items():
        if actual[key].keys() != row.keys(): raise ValueError('预算节点字段缺失或增加')
        for field,value in row.items():
            found = actual[key][field]
            # 描述包含学校动态计算的金额提示；实际归属和全部金额分别核对。
            if field == 't.t_desc': continue
            if field == 't.amt':
                if (not isinstance(found,str) or not re.fullmatch(r'(?:\d+|[1-9]\d{0,2}(?:,\d{3})+)(?:\.\d{1,2})?',found)
                        or money(found.replace(',','')) != money(value.replace(',',''))):
                    raise ValueError('预算节点金额不符：' + key)
            elif found != value: raise ValueError('预算节点未改字段不符：' + key + '/' + field)
    return {'stage':'expenses','verified_rows':len(target),'changed_rows':list(plan['changes']),
            'independent_http_readback':True,'outcome':outcome}


def verify_completed_empty_funding(c, plan, envelope, read, outcome):
    """单经费首次选择返回pass，但可能只持久化卡号。须交叉核对预算树和经费栏。"""
    from finance_native_create import checked

    save = envelope['result']
    projects = [item['code'] for item in c['funding']]
    if (c.get('budget_allocation_mode') != 'system_default_single_funding'
            or len(projects) != 1 or plan['changes'] != {'projects':projects}
            or plan['original'] != {'budget_rows':[]} or plan['bill'].get('t.uni_prj_code') != ''):
        raise ValueError('此经费回读核对仅适用从空预算首次选择单经费')
    code = projects[0]
    candidate = plan['candidates']
    if len(candidate) != 1 or candidate[0].get('code') != code:
        raise ValueError('经费候选与冻结原计划不符')
    select = ('select-other:' if candidate[0].get('external') else 'select:') + code
    names = ['initialize', select, 'save']
    responses = save.get('responses', [])
    if (any(save.get(k) is not True for k in ['ok','complete','system_write','save_dispatched'])
            or save.get('business_transport') != 'native_http'
            or any(save.get(k) != plan[k] for k in ['original','changes','candidates','definition_sha256','bill'])
            or save.get('steps') != [{'name':name,'state':'accepted'} for name in names]
            or [item.get('name') for item in responses] != names or responses[-1].get('text') != 'pass'
            or not save.get('requests') or any(item.get('status') != 'received' for item in save['requests'])):
        raise ValueError('经费原任务没有完整的已返回保存证据')

    reference = read.get('funding_readback')
    if not isinstance(reference, dict):
        raise ValueError('须恢复原任务并取得完整经费栏与预算树独立回读')
    funding = checked(reference)
    bill = read.get('result',{}).get('bill',{})
    for observed, domain in [(read,'categories'),(funding,'funding')]:
        result = observed.get('result',{})
        if (observed.get('phase') != 'script_completed' or observed.get('operation_kind') != 'read'
                or observed.get('tab_id') != c['tab_id'] or observed.get('browser_transport') != read.get('browser_transport')
                or not observed.get('dispatch_intent_at_utc')
                or datetime.fromisoformat(observed['dispatch_intent_at_utc']) <= datetime.fromisoformat(envelope['executed_at_utc'])
                or result.get('complete') is not True or result.get('ok') is not True
                or result.get('business_transport') != 'native_http' or result.get('action') != 'bill-read'
                or result.get('system_write') is not False or result.get('domain') != domain
                or result.get('bill') != bill or any(result.get(k) != c[k] for k in ('case_id','serial','expected_userid'))):
            raise ValueError('经费栏与预算树须为原任务结束后的同单完整独立回读')
    if (bill.get('t.serial_no') != c['serial'] or not bill.get('t.REQ_INFO','').startswith(c['expected_userid']+'-')
            or bill != {**plan['bill'],'t.uni_prj_code':bill.get('t.uni_prj_code')}):
        raise ValueError('原草稿有未解释的变化')
    budget_sections = read['result']['sections']
    fund_sections = funding['result']['sections']
    if (len(budget_sections) != 1 or budget_sections[0].get('funcno') != '307'
            or budget_sections[0].get('kind') != 'grid' or budget_sections[0].get('complete') is not True
            or budget_sections[0].get('rows') != [] or len(fund_sections) != 1
            or fund_sections[0].get('funcno') != '242' or fund_sections[0].get('kind') != 'grid'
            or fund_sections[0].get('complete') is not True):
        raise ValueError('须完整预算树无分配及完整经费栏')
    rows = fund_sections[0]['rows']
    selected = [row.get('t.uni_prj_code') for row in rows if row.get('t.select_flag') == '已选']
    if any(not re.fullmatch(r'0+(?:\.0{1,2})?',str(row.get('t.bx_amt'))) for row in rows):
        raise ValueError('经费栏含有金额或金额未核实')
    persisted = bill['t.uni_prj_code']
    if (outcome,persisted,selected) not in [('not_applied','',[]),('needs_correction',code,[code])]:
        raise ValueError('经费卡持久化结果与ACK结论不符')
    return {'stage':'funding','outcome':outcome,'independent_http_readback':True,
            'original_save_dispatched':True,'selected_projects':selected,'verified_rows':0,
            'allocation_stage_required':True,'full_save_verified':False}


def verify_funding_context_rejection(c,plan,envelope,read):
    """Account for a stopped funding operation whose persisted bill did not change."""
    save=envelope['result'];r=read.get('result',{});steps=save.get('steps',[])
    if (c.get('bound_procedures')is not True or save.get('ok')is not False
            or save.get('state')!='unknown_save_readback_required' or save.get('save_dispatched')is not True
            or steps[:1]!=[{'name':'initialize','state':'accepted'}] or steps[-1:]!=[{'name':'save','state':'dispatched'}]
            or any(s.get('state')!='accepted' or not s.get('name','').startswith(('select:','select-other:')) for s in steps[1:-1])
            or any(save.get('prepared',{}).get(k)!=plan.get(k) for k in ['original','changes','candidates','definition_sha256','bill'])
            or read.get('phase')!='script_completed' or r.get('ok')is not True or r.get('complete')is not True
            or r.get('action')!='bill-read' or r.get('domain')!='categories' or r.get('system_write')is not False
            or r.get('business_transport')!='native_http'
            or any(r.get(k)!=c[k] for k in ['case_id','serial','expected_userid'])
            or r.get('bill')!=plan['bill'] or plan['bill'].get('t.status')!='-99'
            or plan['bill'].get('t.lc_finish')!='F'):
        raise ValueError('原经费操作尚未证明已停止且持久单据未变')
    sections=r.get('sections',[])
    if (len(sections)!=1 or sections[0].get('funcno')!='307' or sections[0].get('kind')!='grid'
            or sections[0].get('complete')is not True or sections[0].get('rows')!=plan['original'].get('budget_rows')):
        raise ValueError('经费失败后的完整预算发生变化')
    return {'stage':'funding','outcome':'needs_correction','independent_http_readback':True,
            'persistent_funding_unchanged':True,'temporary_selection_may_have_changed':True,
            'original_response_error':save['error'],'full_save_verified':False,'repair_required':True}


def funding_unconfirmed_response(config, save):
    """仅在终次保存已派发时，允许后续完整且逐组一致的持久回读核定结果。"""
    steps = save.get('steps', [])
    if (config.get('bound_procedures') is not True or save.get('ok') is not False
            or save.get('state') != 'unknown_save_readback_required'
            or save.get('save_dispatched') is not True or save.get('system_write') is not True
            or len(steps) < 2 or steps[0] != {'name': 'initialize', 'state': 'accepted'}
            or steps[-1] != {'name': 'save', 'state': 'dispatched'}
            or any(s.get('state') != 'accepted' or not s.get('name', '').startswith(('select:', 'select-other:')) for s in steps[1:-1])):
        return False
    if save.get('error') == 'FUNDING_API_REQUEST_UNKNOWN:commonUpdate_responseButtonEvent.action:error:http=0:ready=0:text=error':
        funding = config.get('funding', [])
        if len(funding) != 1 or config.get('budget_allocation_mode') != 'system_default_single_funding':
            return False
        names = [step['name'] for step in steps[:-1]]
        responses = save.get('responses', [])
        return (len(names) == 2 and names[1] == 'select:' + funding[0]['code']
                and [response.get('name') for response in responses] == names
                and responses[-1].get('text') == 'pass')
    requests = save.get('requests')
    return (save.get('error') == 'NATIVE_PROTOCOL_RESPONSE_UNKNOWN'
            and (requests is None or bool(requests) and requests[-1].get('endpoint') == 'common_callProc.action'
                 and requests[-1].get('status') == 'received'))


def verify_funding(config, read, plan, outcome):
    from validate_config import money
    sections = [s for s in read.get('sections',[]) if s.get('funcno') == '307' and s.get('kind') == 'grid']
    if len(sections) != 1 or sections[0].get('complete') is not True:
        raise ValueError('经费须由持久预算树完整独立回读，不用临时选择标记代替')
    rows = sections[0]['rows']
    if outcome == 'not_applied':
        if rows != plan['original']['budget_rows']: raise ValueError('派发前拒绝后的原预算已变化')
    else:
        leaves = [r for r in rows if r.get('t.tlevel') == '2']
        if (not leaves or any(r.get('t.serial_no') != config['serial'] for r in rows)
                or len({r.get('t.ord') for r in rows}) != len(rows)
                or {r.get('t.uni_prj_code') for r in leaves} != {f['code'] for f in config['funding']}
                or any(not isinstance(r.get('t.amt'),str) or not re.fullmatch(r'\d+(?:\.\d{1,2})?',r['t.amt']) for r in leaves)
                or sum((money(r['t.amt']) for r in leaves),money('0')) != money(config['expected_amount'])):
            raise ValueError('保存后的经费集合或预算总额不符')
    return {'stage':'funding','verified_rows':len(rows),'selected_projects':[f['code'] for f in config['funding']],
            'allocation_stage_required':True,'independent_http_readback':True,'outcome':outcome}


def verify_payments(target, read, plan, outcome):
    from validate_config import money
    sections = read.get('sections',[])
    derived_departments = []
    derived_unit_flags = []
    if len(sections) != len(target) or {s.get('funcno') for s in sections} != target.keys():
        raise ValueError('支付回读必须包含全部原支付栏')
    for no, rows in target.items():
        matches = [s for s in sections if s.get('funcno') == no and s.get('kind') == 'form']
        if len(matches) != 1: raise ValueError('支付回读行数不符：' + no)
        actual = matches[0]['rows']
        # 全额支付后，未使用的994默认0元行会变为整行空白；
        # 只接原样未修改的精确占位，不接任何项目、备注或真实转账。
        placeholder={'TRANSFER':'转其他费用','ZR_PROJ':'','AMOUNT':'0.00','PROJ_NAME':'','REMARK':''}
        empty={key:''for key in placeholder}
        if(no=='994'and outcome=='saved'and rows==[placeholder]
           and plan.get('original',{}).get('994')==rows and '994'not in plan.get('changes',{})
           and actual==[empty]):rows=[empty]
        # 对公全额支付后，学校会移除未使用的个人0元预填身份。
        # 仅接受整行全空；任何实际个人金额或身份残留仍逐字段核对。
        if(no=='22'and outcome=='saved'and not plan.get('bank_bindings')
           and any(isinstance(row.get('AMOUNT'),str)and row['AMOUNT']and money(row['AMOUNT'])>0 for row in target.get('24',[]))
           and rows==plan.get('original',{}).get('22') and rows
           and all(isinstance(row.get('AMOUNT'),str)and row['AMOUNT']and money(row['AMOUNT'])==0 for row in rows)
           and all(all(v in ('',None)for v in row.values())for row in actual)):
            rows=[{key:''for key in rows[0]}for _ in actual]
        # Native save removes inactive invoice-issuer remittance suggestions.
        # This is accepted only for an explicitly zero-amount original and a
        # wholly empty readback, never for an actual company remittance.
        if(no=='24'and outcome=='saved'and rows and all(isinstance(row.get('AMOUNT'),str)and row['AMOUNT']and money(row['AMOUNT'])==0 for row in rows)
           and all(all(v in ('',None)for v in row.values())for row in actual)):
            rows=[{key:''for key in rows[0]}for _ in actual]
        if no=='24'and outcome=='saved'and len(actual)<len(rows):
            active=[row for row in rows if isinstance(row.get('AMOUNT'),str)and row['AMOUNT']and money(row['AMOUNT'])>0]
            inactive=[row for row in rows if row not in active]
            # Only native, unallocated suggestions may disappear. A zeroed
            # former payment or any active company must still fail verification.
            if(active and len(actual)==len(active)and all(row in plan.get('original',{}).get('24',[]) and money(row['AMOUNT'])==0 for row in inactive)):
                rows=active
        if no=='24'and rows and any(row.get('BANKSNAME') for row in rows):
            identity=lambda row:(row.get('TAXPAYER_ORD',''),row.get('BANKACNT',''))
            if len({identity(row)for row in rows})!=len(rows)or len({identity(row)for row in actual})!=len(actual):raise ValueError('对公回读身份重复')
            rows=sorted(rows,key=identity);actual=sorted(actual,key=identity)
        if len(actual)!=len(rows):raise ValueError('支付回读行数不符：'+no)
        if no == '22':
            if len({r.get('SNO') for r in actual}) != len(actual): raise ValueError('收款人回读重复')
            actual = sorted(actual,key=lambda r:r.get('SNO',''));rows = sorted(rows,key=lambda r:r['SNO'])
        for expected, found in zip(rows,actual):
            for key,value in expected.items():
                if key not in found: raise ValueError('支付回读字段缺失：' + no + '/' + key)
                observed = '' if found[key] is None else found[key]
                if key in {'DEPART','REMARK'}:
                    if isinstance(observed,str)and not observed.strip():observed=''
                    if isinstance(value,str)and not value.strip():value=''
                # 对已核本人历史单的无税号单位，新空白行的隐藏“是否委托”
                # 在学校保存后默认归一为N；只接受同户同账户的新行及明确N。
                if (no == '24' and key == 'IS_ENTRUST_BJ_LABORATORY' and outcome == 'saved'
                        and value == '' and observed == 'N'
                        and not any(r.get('BANKACNT') == expected.get('BANKACNT')
                                    for r in plan.get('original', {}).get('24', []))):
                    bindings = [b for b in plan.get('corporate_bindings', [])
                                if b.get('name') == expected.get('BANKSNAME')
                                and b.get('account') == expected.get('BANKACNT')
                                and b.get('bank_name') == expected.get('BANKNAME')]
                    proof = bindings[0].get('non_taxpayer_reference', {}) if len(bindings) == 1 else {}
                    if (proof.get('schema') == 'ustc-paid-non-taxpayer-reference-v1'
                            and proof.get('paid') is True and proof.get('taxpayer_ord') == ''
                            and expected.get('TAXPAYER_ORD') == ''):
                        derived_unit_flags.append({'name': expected['BANKSNAME'], 'is_entrust': 'N'})
                        continue
                # A newly selected person has no prior department to preserve.
                # The school fills this display field on save. Accept it only
                # for a new, uniquely frozen bank identity; all payment fields
                # below still have to match, including account and bank key.
                if (no == '22' and key == 'DEPART' and outcome == 'saved'
                        and value == '' and isinstance(observed, str) and observed
                        and not any(r.get('SNO') == expected.get('SNO')
                                    for r in plan.get('original', {}).get('22', []))):
                    bindings = [b for b in plan.get('bank_bindings', [])
                                if b.get('person_id') == expected.get('SNO')]
                    fields = {'person_id':'SNO', 'name':'SNAME', 'account':'BANKACNT',
                              'bank':'BANKNAME', 'key':'KEY'}
                    if (len(bindings) == 1 and all(expected.get(field) == bindings[0].get(key)
                                                   and key in bindings[0] for key, field in fields.items())
                            and expected.get('CNT1') == bindings[0]['account']):
                        derived_departments.append({'person_id':expected['SNO'], 'department':observed})
                        continue
                if key == 'AMOUNT' or no == '19' and key.endswith('_AMT'):
                    if value == '' and observed == '': continue
                    if (not isinstance(observed,str) or not re.fullmatch(r'(?:\d+|[1-9]\d{0,2}(?:,\d{3})+)(?:\.\d{1,2})?',observed)
                            or money(observed.replace(',','')) != money(value)):
                        raise ValueError('支付金额不符：' + no + '/' + key)
                elif observed != value: raise ValueError('收款身份、卡绑定或未改字段不符：' + no + '/' + key)
    return {'stage':'payments','verified_sections':len(target),'verified_recipients':len(target['22']),
            'independent_http_readback':True,'outcome':outcome,
            **({'server_derived_departments':derived_departments} if derived_departments else {}),
            **({'server_derived_unit_flags':derived_unit_flags} if derived_unit_flags else {})}


def verify_stage_save_source(c, plan, verification, envelope):
    from finance_frozen_recovery import frozen_text, original_script
    receipt = Path(verification['save_receipt'])
    script = receipt.with_suffix('.js').resolve()
    keys = ['original','changes','definition_sha256']
    keys += {'basic':['teacher'],'funding':['candidates'],'notes':['scope'],'pre-review':['slots']}.get(c['stage'],[])
    if c['stage'] == 'payments':
        keys += ['bank_bindings','bank_check_flag'] + [key for key in ['card_bindings','corporate_bindings'] if key in plan]
    config = {**c,'expected_plan':{key:plan[key] for key in keys}}
    adapter = Path(verification['input']).parent/'native-stage-adapter.js'
    method = 'reimbursement'+c['stage'].title().replace('-','')+'Save'
    code = frozen_text(adapter,c.get('adapter_sha256'),error='原阶段保存源码或marker漂移')
    text = '(async()=>{\n'+code+'\nreturn await '+method+'('+json.dumps(config,ensure_ascii=False)+');\n})()'
    if (envelope.get('script') != str(script) or envelope.get('tab_id') != c['tab_id']
            or envelope.get('operation_kind') != 'write' or envelope.get('no_replay') is not True
            or not re.fullmatch(r'reimbursement-result-[a-f0-9]{32}',str(envelope.get('result_marker','')))):
        raise ValueError('原阶段保存源码或marker漂移')
    original_script(envelope,text,path=script,error='原阶段保存源码或marker漂移')
    return code


def recover_original(input_path,output,c,paths):
    from finance_native_create import ref,frozen,read,sha
    from finance_backend import assert_original_transport
    from edge_runtime import browser_lock,read_marker
    from registered_page_owner import RegisteredPageOwner
    from assistant_api import atomic_json
    stage=c['stage'];pending=read(paths['state'].parent/'pending_write.json');v=pending.get('verification',{})
    if v.get('schema')!=SCHEMA or v.get('input')!=str(input_path)or v.get('input_sha256')!=sha(input_path)or pending.get('operation')!='step:'+stage:raise ValueError('只恢复原HTTP阶段意图')
    plan=read(v['prepare_receipt'])['result'];validate_plan(c,plan)
    if sha(v['prepare_receipt'])!=v['prepare_sha256']:raise ValueError('原阶段准备来源变化')
    if Path(v['save_receipt']).resolve() != (Path(pending['output_directory'])/'output.json').resolve():
        raise ValueError('原阶段保存回执与待回读意图不符')
    old = read(v['save_receipt'])
    adapter = verify_stage_save_source(c,plan,v,old)
    binding = {**ref(v['save_receipt']),'script_reexecuted':False}
    if old.get('phase')=='script_completed':saved={**old,'original_marker_recovery':binding}
    else:
        if old.get('phase')in {'not_dispatched','intent_prepared'}or not re.fullmatch(r'reimbursement-result-[a-f0-9]{32}',str(old.get('result_marker',''))):raise ValueError('原阶段未派发或缺marker')
        assert_original_transport(old)
        with browser_lock():body=read_marker(old['result_marker'],c['tab_id'],timeout=45)
        if not isinstance(body,dict):raise ValueError('原阶段marker尚未返回')
        saved={**old,'phase':'script_completed','result':body,'executed_at_utc':datetime.now().astimezone().isoformat(),'original_marker_recovery':binding}
    recovered=Path(output).parent/'original-stage-result.json';frozen(recovered,saved)
    config={**c,'execute':False};own_reader=stage=='categories'or stage in {'funding','expenses'}and bool(plan['original'].get('implicit_default'));reader='reimbursement'+stage.title()+'Prepare'if own_reader else'reimbursementBusinessApi'
    if not own_reader:config.update(action='bill-read',domain=READ_DOMAINS[stage],contracts=c['budget_contracts']if stage=='funding'else c['contracts'])
    def read_only(receipt, call_config):
        script=Path(receipt).with_suffix('.js')
        with script.open('x',encoding='utf-8',newline='\n') as stream:
            stream.write('(async()=>{\n'+adapter+'\nreturn await '+reader+'('+json.dumps(call_config,ensure_ascii=False)+');\n})()')
        script.chmod(0o600)
        RegisteredPageOwner.before_child_dispatch(c['tab_id'])
        result=subprocess.run([sys.executable,str(ROOT/'tools/edge_runtime.py'),str(script),'--output',str(receipt),'--tab-id',c['tab_id'],'--operation-kind','read','--quiet'])
        if not Path(receipt).is_file():raise ValueError('原阶段恢复后缺独立回读，保留pending')
        return result.returncode

    status = read_only(output,config)
    observed = read(output)
    observed['original_save_recovery'] = ref(recovered)
    if (status == 0 and stage == 'funding' and not own_reader
            and saved['result'].get('state') == 'saved_independent_readback_required'
            and plan['original'] == {'budget_rows':[]}
            and any(section.get('funcno')=='307' and section.get('rows')==[]
                    for section in observed.get('result',{}).get('sections',[]))):
        funding = output.with_name('funding-readback.json')
        status = read_only(funding,{**config,'domain':'funding','contracts':c['contracts']})
        observed['funding_readback'] = ref(funding)
    atomic_json(output,observed)
    return status


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--input',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    p.add_argument('--recover',action='store_true');a=p.parse_args();return run(a.input,a.output,recover=a.recover)


if __name__ == '__main__': raise SystemExit(main())
