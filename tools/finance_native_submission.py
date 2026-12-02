"""提交选项原生HTTP合同：原pending、只读准备和独立全量选项回读。"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
ROOT=Path(__file__).resolve().parents[1]
if str(ROOT)not in sys.path:sys.path.insert(0,str(ROOT))
from finance_native_create import sha,ref,checked,checked_text,frozen,read
SCHEMA='ustc-native-submission-options-v1'


def script(c,method,extra=None):
    return '(async()=>{'+checked_text(c['adapter'])+';return await '+method+'('+json.dumps({**c,**(extra or{})},ensure_ascii=False)+');})()'


def command(service,request,folder):
    from submission_plan import validate_action_plan
    p=request['parameters'];bundle,paths=service.resolve(request['case_id']);form=read(paths['form']);plan=p.get('plan')
    if p.get('action')not in {'inspect','options','options-recover'}or set(p)-{'action','plan','tab_id','job_id'}:raise ValueError('原生提交选项仅inspect/options/options-recover')
    # 选项恢复只读原保存意图，授权口径与原options保存一致。
    validate_action_plan(plan,form,'options' if p['action']=='options-recover' else p['action'])
    if p['action']=='options-recover'and not p.get('job_id'):raise ValueError('选项恢复须引用原保存任务')
    if p.get('job_id'):
        if p['action']not in {'inspect','options-recover'}or request['execute']:raise ValueError('原选项源码引用仅用于独立只读检查')
        origin=service.job_folder(request['case_id'],p['job_id']);prior=read(origin/'request.json');c=read(origin/'native-submission-input.json')
        if(prior.get('operation')!='submission'or prior['parameters'].get('action')!='options'or service.result(request['case_id'],p['job_id'])['status']in {'queued','running'}or
           c['case_id']!=request['case_id']or c['plan']!=plan or c['tab_id']!=p['tab_id']or c['form']!=ref(paths['form'])):raise ValueError('原选项计划、源码或当前单据不同')
        if p['action']=='options-recover':return[service.python,str(ROOT/'tools/finance_native_submission.py'),'--input',str(origin/'native-submission-input.json'),'--output',str(folder/'output.json'),'--recover']
        c={**c,'action':'inspect','execute':False};path=folder/'native-submission-input.json';frozen(path,c)
        return[service.python,str(ROOT/'tools/finance_native_submission.py'),'--input',str(path),'--output',str(folder/'output.json')]
    who=request.get('account_userid')or plan.get('expected_userid')or form.get('expected_userid')or os.environ.get('REIMBURSEMENT_EXPECTED_USERID');tab=p.get('tab_id')
    if not isinstance(who,str)or not re.fullmatch(r'[A-Za-z0-9]{2,40}',who)or form.get('expected_userid')not in (None,'',who)or os.environ.get('REIMBURSEMENT_EXPECTED_USERID')not in (None,who):raise ValueError('须明确本案提交账号')
    if (request['execute']or p['action']=='inspect')and(not isinstance(tab,str)or not re.fullmatch(r'\d+',tab)):raise ValueError('提交选项检查须明确当前tab')
    if p['action']=='inspect'and request['execute']:raise ValueError('inspect不写入')
    if form.get('system_mode','daily')not in {'daily','remuneration'}:raise ValueError('未适配业务类型')
    c={'schema':SCHEMA,'case_id':request['case_id'],'serial':form['serial'],'expected_amount':form['amount'],'expected_userid':who,
       'plan':plan,'action':p['action'],'execute':request['execute'],'tab_id':tab,'request_id':request['request_id'],'bundle':str(bundle),
       'form':ref(paths['form']),'basic_contracts':read(ROOT/'data/finance_business_contracts.json')['domains']['basic'],
       'submission_contract':read(ROOT/'data/finance_submission_contract.json')}
    if form.get('system_mode')=='remuneration':
        from finance_native_remuneration import verify_bound_case
        verify_bound_case(form);p0=form['remuneration']['creation_plan'];original=checked({'path':p0['plan'],'sha256':p0['sha256']})
        c.update(system_mode='remuneration',activity=original['activity'],remuneration_contract=original['remuneration_contract'],payment_contracts=read(ROOT/'data/finance_business_contracts.json')['domains']['payments'])
    return freeze_task(service, folder, c)


def stage_command(service, request, folder):
    from finance_options import basic_targets, option_plan
    from validate_config import validate_context
    bundle, paths = service.resolve(request['case_id'])
    form = read(paths['form'])
    if form.get('system_mode', 'daily') != 'daily':
        raise ValueError('stage options当前只适配智能报销草稿，薪酬单继续使用原选项入口')
    who = request.get('account_userid') or form.get('expected_userid') or os.environ.get('REIMBURSEMENT_EXPECTED_USERID')
    tab = request['parameters'].get('tab_id')
    if (not isinstance(who, str) or not re.fullmatch(r'[A-Za-z0-9]{2,40}', who)
            or form.get('expected_userid') not in (None, '', who)
            or os.environ.get('REIMBURSEMENT_EXPECTED_USERID') not in (None, who)):
        raise ValueError('选项阶段须明确本案办理账号')
    if (request['execute'] or tab is not None) and not re.fullmatch(r'\d+', str(tab or '')):
        raise ValueError('选项阶段须明确当前财务标签')
    validate_context(form)
    case_id, serial, amount = form['case_id'], form['serial'], form['amount']
    if case_id != request['case_id']:
        raise ValueError('选项阶段须已绑定本案草稿')
    options, plan = option_plan(form)
    c = {'schema': SCHEMA, 'case_id': case_id, 'serial': serial, 'expected_amount': amount,
         'expected_userid': who, 'tab_id': tab, 'action': 'options', 'execute': request['execute'],
         'request_id': request['request_id'], 'bundle': str(bundle), 'form': ref(paths['form']), 'plan': plan,
         'effective_options': options, 'options_basic': basic_targets(form, options),
         'noop_only': request['parameters'].get('noop_only', False),
         'basic_contract': read(ROOT/'data/finance_basic_contract.json'),
         'basic_contracts': read(ROOT/'data/finance_business_contracts.json')['domains']['basic'],
         'submission_contract': read(ROOT/'data/finance_submission_contract.json')}
    return freeze_task(service, folder, c)


def freeze_task(service, folder, c):
    from finance_http import source
    adapter=folder/'native-submission-adapter.js';code=source('submission')
    if adapter.exists():
        if adapter.read_text()!=code:raise ValueError('原提交选项源码漂移')
    else:
        with adapter.open('x',encoding='utf-8',newline='\n')as stream:stream.write(code)
        adapter.chmod(0o600)
    c['adapter']=ref(adapter);path=folder/'native-submission-input.json';frozen(path,c)
    return [service.python,str(ROOT/'tools/finance_native_submission.py'),'--input',str(path),'--output',str(folder/'output.json')]


def browser(c,method,output,extra=None):
    from registered_page_owner import RegisteredPageOwner
    path=Path(output).with_suffix('.js')
    with path.open('x',encoding='utf-8',newline='\n')as stream:stream.write(script(c,method,extra))
    path.chmod(0o600);RegisteredPageOwner.before_child_dispatch(c['tab_id'])
    subprocess.run([sys.executable,str(ROOT/'tools/edge_runtime.py'),str(path),'--output',str(output),'--tab-id',c['tab_id'],
                   '--operation-kind','write'if method=='reimbursementSubmissionOptions'else'read','--quiet'],check=False)
    if not Path(output).exists():raise ValueError('原提交选项子任务未留下回执，保留pending')
    return read(output)


def validate_prepare(c,envelope):
    p=envelope.get('result',{})
    if envelope.get('phase')!='script_completed'or envelope.get('tab_id')!=c['tab_id']or p.get('ok')is not True or p.get('complete')is not True or p.get('action')!='submission-options-prepare'or p.get('business_transport')!='native_http'or p.get('system_write')is not False or p.get('save_dispatched')is not False or any(p.get(k)!=c[k]for k in ['case_id','serial','expected_userid'])or p.get('definition_sha256')!=c['submission_contract']['definition_sha256']:raise ValueError('须原生完整同单提交选项准备')
    if 'effective_options' in c:
        from finance_options import needs_owner
        if (p.get('effective_options') != c['effective_options']
                or p.get('requires_owner_confirmation') != needs_owner(c['effective_options'])):
            raise ValueError('原生选项回执不属于冻结的有效选项')
    return p


def run(input_path,output,recover=False):
    from operator_support import bundle
    from reimburse import acknowledge, begin_write
    from submission_plan import validate_action_plan
    c=read(input_path);_,paths=bundle(c['bundle']);form=checked(c['form']);checked_text(c['adapter']);output=Path(output)
    if 'effective_options' in c:
        if recover:
            return recover_options(c, input_path, output, paths)
        return run_stage_options(c, input_path, output, paths, begin_write, acknowledge)
    if recover:
        from edge_runtime import read_marker,browser_lock
        from finance_backend import assert_original_transport
        from assistant_api import atomic_json
        pending=read(paths['state'].parent/'pending_write.json');v=pending.get('verification',{})
        if v.get('schema')!=SCHEMA or v.get('input')!=ref(input_path):raise ValueError('只能恢复原打印选项保存意图')
        plan=validate_prepare(c,checked(v['prepare']));old=read(v['save_receipt'])
        if sha(old['script'])!=old.get('source_sha256')or Path(old['script']).read_text()!=script(c,'reimbursementSubmissionOptions',{'expected_plan':plan,'pending_registered':True}):raise ValueError('原选项源码已改变')
        if old.get('phase')=='script_completed':saved=old
        else:
            if old.get('phase')in {'not_dispatched','intent_prepared'}or not re.fullmatch(r'reimbursement-result-[a-f0-9]{32}',str(old.get('result_marker',''))):raise ValueError('原选项尚未派发或缺marker')
            assert_original_transport(old)
            with browser_lock():body=read_marker(old['result_marker'],c['tab_id'],timeout=45)
            if not isinstance(body,dict):raise ValueError('原选项marker尚未返回，继续保留原意图')
            saved={**old,'phase':'script_completed','result':body,'executed_at_utc':datetime.now().astimezone().isoformat(),'original_marker_recovery':{**ref(v['save_receipt']),'script_reexecuted':False}}
        target=output.parent/'original-options-result.json';frozen(target,saved)
        observed=browser({**c,'action':'inspect','execute':False},'reimbursementSubmissionPrepare',output)
        validate_prepare(c,observed);observed['original_save_recovery']=ref(target);atomic_json(output,observed);return 0
    validate_action_plan(c['plan'],form,c['action'])
    if c['action']=='options'and not c['execute']:
        frozen(output,{'ok':True,'schema':SCHEMA,'state':'preview','business_transport':'native_http','system_write':False,'finalApproval':False});return 0
    if c['action']=='inspect':
        observed=browser(c,'reimbursementSubmissionPrepare',output);validate_prepare(c,observed);return 0
    prepared_path=output.parent/'native-submission-prepare.json';observed=browser(c,'reimbursementSubmissionPrepare',prepared_path);plan=validate_prepare(c,observed)
    checked(c['form']);v={'schema':SCHEMA,'input':ref(input_path),'prepare':ref(prepared_path),'save_receipt':str(output)}
    begin_write(paths,read(paths['form']),'submission:options',output.parent,v)
    result=browser(c,'reimbursementSubmissionOptions',output,{'expected_plan':plan,'pending_registered':True})
    return 0 if result.get('phase')=='script_completed'and result.get('result',{}).get('ok')is True else 2


def run_stage_options(c, input_path, output, paths, begin_write, acknowledge):
    from finance_options import needs_owner
    if not c['execute'] and c['tab_id'] is None:
        needs = needs_owner(c['effective_options'])
        frozen(output, {'ok': True, 'state': 'preview', 'effective_options': c['effective_options'],
                        'requires_owner_confirmation': needs, 'system_write': False, 'save_dispatched': False,
                        **({'message': '需要owner确认并补材料'} if needs else {})})
        return 0
    if not c['execute']:
        validate_prepare(c, browser(c, 'reimbursementSubmissionPrepare', output))
        return 0
    prepared_path = output.parent/'native-submission-prepare.json'
    observed = browser(c, 'reimbursementSubmissionPrepare', prepared_path)
    plan = validate_prepare(c, observed)
    if plan['requires_owner_confirmation']:
        frozen(output, {**observed, 'result': {**plan, 'state': 'owner_confirmation_required'}})
        return 0
    has_changes = bool(plan['changes'] or (plan['basic_options'] or {}).get('changes'))
    if not has_changes:
        frozen(output, {**observed, 'result': {**plan, 'state': 'already_matches'}})
        return 0
    if c['noop_only']:
        raise ValueError('选项存在差异，noop_only在登记pending前停止')
    checked(c['form'])
    verification = {'schema': SCHEMA, 'input': ref(input_path), 'prepare': ref(prepared_path),
                    'save_receipt': str(output)}
    begin_write(paths, read(paths['form']), 'submission:options', output.parent, verification)
    saved = browser(c, 'reimbursementSubmissionOptions', output,
                    {'expected_plan': plan, 'pending_registered': True})
    if saved.get('phase') != 'script_completed' or saved.get('result', {}).get('ok') is not True:
        return 2
    target = output.parent/'native-options-readback.json'
    browser({**c, 'action': 'inspect', 'execute': False}, 'reimbursementSubmissionPrepare', target)
    acknowledge(paths, target, '同案固定HTTP独立回读，逐项核对选项及未修改辅助证据', 'saved')
    return 0


def original_save(c, p, saved):
    from finance_frozen_recovery import original_script
    original_script(saved, script(c, 'reimbursementSubmissionOptions',
                                  {'expected_plan': p, 'pending_registered': True}))


def recover_options(c, input_path, output, paths):
    from assistant_files import atomic_json
    from edge_runtime import browser_lock, read_marker
    from finance_backend import assert_original_transport
    pending = read(paths['state'].parent/'pending_write.json')
    v = pending.get('verification', {})
    if (v.get('schema') != SCHEMA or v.get('input') != ref(input_path)
            or pending.get('operation') != 'submission:options'
            or any(pending.get(key) != c[key] for key in ('case_id', 'serial'))
            or Path(v['save_receipt']).resolve() != Path(pending['output_directory']).resolve()/'output.json'):
        raise ValueError('只恢复本案原选项pending')
    plan = validate_prepare(c, checked(v['prepare']))
    original_receipt = Path(v['save_receipt'])
    saved = read(original_receipt)
    original_save(c, plan, saved)
    if saved.get('phase') != 'script_completed':
        marker = saved.get('result_marker', '')
        if saved.get('phase') in {'not_dispatched', 'intent_prepared'} or not re.fullmatch(r'reimbursement-result-[a-f0-9]{32}', marker):
            raise ValueError('原选项保存未派发或缺原marker')
        assert_original_transport(saved)
        with browser_lock():
            body = read_marker(marker, c['tab_id'], timeout=45)
        if not isinstance(body, dict):
            raise ValueError('原选项marker尚未返回')
        saved = {**saved, 'phase': 'script_completed', 'result': body,
                 'executed_at_utc': datetime.now(timezone.utc).isoformat(),
                 'original_marker_recovery': {**ref(original_receipt), 'script_reexecuted': False}}
    original = output.parent/'original-options-result.json'
    frozen(original, saved)
    observed = browser({**c, 'action': 'inspect', 'execute': False}, 'reimbursementSubmissionPrepare', output)
    validate_prepare(c, observed)
    atomic_json(output, {**observed, 'original_save_recovery': ref(original)})
    return 0


def verify_ack(paths,previous,envelope,outcome):
    v=previous['verification'];c=checked(v['input']);prepare=checked(v['prepare']);p=validate_prepare(c,prepare);saved=read(v['save_receipt'])
    if 'effective_options' not in c and envelope.get('original_save_recovery'):
        # 旧submission options路径：只接受绑定原marker的恢复回执；stage options另由下方核对。
        recovered=checked(envelope['original_save_recovery']);binding=recovered.get('original_marker_recovery',{})
        if saved.get('phase')!='script_completed'and(binding.get('path')!=str(Path(v['save_receipt']).resolve())or binding.get('sha256')!=sha(v['save_receipt'])or binding.get('script_reexecuted')is not False):raise ValueError('选项恢复未绑定原marker')
        if any(recovered.get(k)!=saved.get(k)for k in ['script','source_sha256','tab_id','result_marker']):raise ValueError('选项恢复身份不同')
        saved=recovered
    if c.get('schema')!=SCHEMA or previous.get('operation')!='submission:options'or any(previous.get(k)!=c[k]for k in ['case_id','serial'])or Path(v['save_receipt']).resolve()!=(Path(previous['output_directory'])/'output.json').resolve():raise ValueError('原提交选项意图不同')
    checked(c['form'])
    from finance_frozen_recovery import frozen_text
    if 'effective_options' in c and envelope.get('original_save_recovery'):
        recovered_ref = envelope['original_save_recovery']
        if Path(recovered_ref['path']).resolve() != Path(envelope['script']).resolve().parent/'original-options-result.json':
            raise ValueError('原选项恢复回执须与独立回读同任务')
        recovered = checked(recovered_ref)
        if saved.get('phase') == 'script_completed':
            if recovered != saved:
                raise ValueError('原选项完整回执不同')
        elif (recovered.get('original_marker_recovery') != {**ref(v['save_receipt']), 'script_reexecuted': False}
              or any(recovered.get(k) != saved.get(k) for k in ('script','source_sha256','result_marker','tab_id'))):
            raise ValueError('原选项marker恢复回执不同')
        saved = recovered
    s = saved.get('result', {})
    if(saved.get('phase')!='script_completed'or saved.get('tab_id')!=c['tab_id']or s.get('action')!='submission-options-save'or any(s.get(k)!=c[k]for k in ['case_id','serial','expected_userid'])):raise ValueError('原提交选项尚未取得同任务完整停止回执，先恢复原marker')
    original_save(c, p, saved)
    observed=validate_prepare(c,envelope)
    if not envelope.get('dispatch_intent_at_utc')or datetime.fromisoformat(envelope['dispatch_intent_at_utc'])<=datetime.fromisoformat(saved['executed_at_utc']):raise ValueError('独立选项回读须晚于原保存结束')
    # Parse only the exact fixed reader invocation and compare its owning inputs.
    code=frozen_text(envelope['script'],envelope.get('source_sha256'));prefix='(async()=>{'+checked_text(c['adapter'])+';return await reimbursementSubmissionPrepare('
    if not code.startswith(prefix)or not code.endswith(');})()'):raise ValueError('不是原固定选项读取适配器')
    reader=json.loads(code[len(prefix):-len(');})()')])
    for key in ['case_id','serial','expected_amount','expected_userid','plan','tab_id','form','basic_contracts','submission_contract','system_mode','activity','remuneration_contract','payment_contracts','effective_options','options_basic','basic_contract']:
        if reader.get(key)!=c.get(key):raise ValueError('独立读取输入与原选项意图不同：'+key)
    if 'effective_options' in c:
        return verify_profile_ack(p, observed, s, outcome)
    if outcome=='saved':target=p['target']
    elif outcome=='staged':
        from copy import deepcopy
        target=deepcopy(p['original']);steps=s.get('steps',[])
        if(not steps or len(steps)>len(p['changes'])or s.get('save_dispatched')is not True or
           s.get('error')not in {'NATIVE_PROTOCOL_LOCAL_KEY','SUBMISSION_API_OPTION_CONTEXT'}or
           len(s.get('requests',[]))!=len(steps)or any(r.get('status')!='received'for r in s['requests'])):raise ValueError('选项部分保存须原脚本结束且每次HTTP响应完整，无传输未知')
        for step,change in zip(steps,p['changes']):
            if any(step.get(k)!=v for k,v in change.items())or step.get('state')not in {'accepted','dispatched'}:raise ValueError('选项部分回读不属于原顺序步骤')
            if change['kind']=='print':target['print']=change['value']
            else:
                matches=[row for row in target['proofs']if all(row[k]==change[k]for k in ['ord','type','guid'])]
                if len(matches)!=1:raise ValueError('辅助证据部分保存身份不唯一')
                matches[0]['selected']=change['value']
    elif outcome=='not_applied':
        if s.get('save_dispatched')is False and s.get('state')=='rejected_before_save':target=p['original']
        elif(s.get('save_dispatched')is True and s.get('ok')is True and s.get('state')=='saved_independent_readback_required'
             and s.get('steps')and len(s['steps'])==len(p['changes'])
             and all(step.get('state')=='accepted'and step.get('native_response')in {'pass','success'}
                     and all(step.get(k)==value for k,value in change.items())for step,change in zip(s['steps'],p['changes']))
             and all(r.get('status')in {'received','reused'}for r in s.get('requests',[]))):target=p['original']
        else:raise ValueError('not_applied须派发前拒绝或原任务完整停止、全部响应明确且独立回读原值')
    else:raise ValueError('只接受完整saved或明确派发前not_applied')
    from copy import deepcopy
    target=deepcopy(target)
    for row in target['proofs']:
        if row['selected'] != 'N':
            continue
        if row['contract'] or (c['plan'].get('fixed_asset_form_exists') is False
                               and row['type'] == '物资不入固定资产表'
                               and row['cells'][2] == '*错误*尚未绑定物资不入固定资产申请表'):
            row['cells'][2] = ''
    if observed['original']!=target:raise ValueError('辅助证据/打印选择或未修改辅助证据不符')
    return {'schema':SCHEMA,'independent_http_readback':True,'proof_groups':len(target['proofs']),'delegate_finance_print':target['print']=='Y','outcome':outcome,'workflow_started_by_action':False,'finalApproval':False}


def verify_profile_ack(prepared, observed, saved, outcome):
    basic = prepared['basic_options']
    expected_basic = (basic or {}).get('original')
    if outcome == 'saved':
        if saved.get('ok') is not True or saved.get('state') != 'saved_independent_readback_required':
            raise ValueError('选项须有完整保存成功回执')
        target = prepared['target']
        if basic:
            expected_basic = {**basic['original'], **basic['changes']}
    elif outcome == 'not_applied':
        if saved.get('save_dispatched') is not False or saved.get('state') != 'rejected_before_save':
            raise ValueError('选项未应用须确认原任务在派发前停止')
        target = prepared['original']
    else:
        raise ValueError('选项恢复只接受完整保存或明确未派发')
    if observed['original'] != target or (observed['basic_options'] or {}).get('original') != expected_basic:
        raise ValueError('独立回读的选项、基础字段或未修改辅助证据不符')
    return {'schema': SCHEMA, 'independent_http_readback': True, 'proof_groups': len(target['proofs']),
            'delegate_finance_print': target['print'] == 'Y', 'effective_options': prepared['effective_options'],
            'outcome': outcome, 'workflow_started_by_action': False, 'finalApproval': False}


if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__);ap.add_argument('--input',type=Path,required=True);ap.add_argument('--output',type=Path,required=True);ap.add_argument('--recover', action='store_true');a=ap.parse_args();raise SystemExit(run(a.input,a.output,a.recover))
