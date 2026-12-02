"""Confirm one frozen native funding warning, then require independent persistence proof."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import sys
from finance_native_create import read, ref, checked, checked_text, frozen, sha

ROOT=Path(__file__).resolve().parents[1]
SCHEMA='ustc-funding-warning-confirmation-v2'
PROC='$9eed298d9fe52ffc5d3ca42a1a325ac5'
RETURN_PROC='$f4d49885b898048c118d6c420973cc8b'


def warning(original, authority):
    body=original.get('result',{})
    responses=body.get('responses',[])
    raw=responses[-1].get('text','') if responses else ''
    if raw.endswith('@'):raw=raw[:-1]
    serial=authority.get('serial');project=authority.get('project')
    amount=authority.get('amount');overrun=authority.get('overrun')
    expected=f'继续保存FUNCUUIDFUNC多项目推荐报错!P!{serial} !P!N,重新选择FUNCNULL;'
    if (original.get('phase')!='script_completed' or body.get('error')!='FUNDING_API_RESPONSE_CONTEXT'
            or body.get('save_dispatched')is not True or not responses or responses[-1].get('name')!='save'
            or not raw.startswith('afterjslocal(dialog:多项目推荐报错;dialogmsg:')
            or f'项目{project}预算项支出分配报销金额：{amount}元，超支{overrun}元' not in raw
            or not raw.endswith('dialogbutton:'+expected+')') or not authority.get('user_text')):
        raise ValueError('必须为用户确认的同单、同经费、同金额预算提示')
    return f'多项目推荐报错!P!{serial} !P!N'


def next_action(envelope,authority,pending,job_id,case_id,tab_id,form):
    """Guide only the current original warning; never act or guide a historical retry."""
    if (pending.get('operation')!='step:funding' or pending.get('case_id')!=case_id
            or Path(pending.get('output_directory','')).name!=job_id):
        return None
    if pending.get('funding_confirmation'):
        return {'tool':'reimbursement_business','arguments':{'case_id':case_id,'action':'funding-prepare','tab_id':tab_id,'expected_userid':form.get('expected_userid')},
                'reason':'原预算确认已派发，只核对正式持久结果，不再确认或保存'}
    permitted=(authority.get('save_job')==job_id and authority.get('serial')==pending.get('serial')
               and authority.get('amount')==form.get('amount') and len(form.get('funding',[]))==1
               and authority.get('project')==form['funding'][0].get('code'))
    try:
        if not permitted:raise ValueError('No bound authority')
        warning(envelope,authority)
    except ValueError:
        return {'tool':'reimbursement_result','arguments':{'case_id':case_id,'job_id':job_id},
                'needed_inputs':['用户对本单这条预算提示的明确确认，登记到本案budget_warning_confirmation'],
                'reason':'学校要求确认超支，本案尚未登记匹配原提示的用户确认；不能自动越过'}
    return {'tool':'reimbursement_stage','arguments':{'case_id':case_id,'stage':'funding','tab_id':tab_id,'warning_job_id':job_id,'execute':True},
            'needed_inputs':['稳定request_id'],'reason':'本案用户已确认同单、同经费及同金额提示，沿原任务续办并独立回读，不重复索取同一确认'}


def rejected_before_injection(result):
    return (result.get('phase')=='unknown' and result.get('injection_acknowledged')is not True
            and result.get('result',{}).get('injection_acknowledged')is False
            and str(result.get('result',{}).get('error','')).endswith('frozen_tab_not_woken'))


def command(service,request,folder):
    from finance_http import source
    from assistant_api import atomic_json
    p=request['parameters']
    if p.get('stage')!='funding' or set(p)!={'stage','tab_id','warning_job_id'} or request['execute']is not True:
        raise ValueError('预算提示续办只接原经费任务')
    _,paths=service.resolve(request['case_id'])
    pending=read(paths['state'].parent/'pending_write.json')
    original_folder=service.job_folder(request['case_id'],p['warning_job_id'])
    if pending.get('output_directory')!=str(original_folder) or pending.get('operation')!='step:funding':
        raise ValueError('只能接续当前原经费提示')
    intent=original_folder/'funding-confirmation-intent.json'
    target=folder/'output.json'
    if intent.exists():
        prior=checked(ref(intent))
        if prior.get('schema')!=SCHEMA:raise ValueError('旧诊断任务仅沿原回执核查，不重发')
        output=Path(prior['output'])
        if output!=target:
            if not output.exists() or not rejected_before_injection(read(output)):
                raise ValueError('原预算确认已派发，须独立回读，禁止重复确认')
            recovery=original_folder/'funding-confirmation-dispatch-recovery.json'
            candidate={'original':ref(output),'input':prior['input'],'output':str(target)}
            frozen(recovery,candidate)
            pending['funding_confirmation_recovery']=ref(recovery)
            atomic_json(paths['state'].parent/'pending_write.json',pending)
        return [service.python,str(Path(__file__)),'--input',prior['input']['path'],'--output',str(target)]
    original=read(original_folder/'output.json');c=read(original_folder/'native-stage-input.json')
    if ref(paths['form'])['sha256']!=c['form_sha256']:raise ValueError('原表单已变化')
    authority=read(paths['case']).get('material_context',{}).get('budget_warning_confirmation',{})
    if (authority.get('serial')!=c['serial'] or authority.get('amount')!=c['expected_amount']
            or authority.get('save_job')!=p['warning_job_id'] or [f['code'] for f in c['funding']]!=[authority.get('project')]):
        raise ValueError('本案预算确认与原任务不符')
    parameter=warning(original,authority)
    adapter=folder/'funding-confirm-adapter.js';adapter.write_text(source('funding'),encoding='utf-8')
    config={**c,'tab_id':p['tab_id'],'adapter':ref(adapter),'warning':ref(original_folder/'output.json'),
            'original_input':ref(original_folder/'native-stage-input.json'),'case_authority':ref(paths['case']),
            'authority':authority,'parameter':parameter,'original_plan':ref(original_folder/'native-stage-prepare.json')}
    path=folder/'funding-confirm-input.json';frozen(path,config)
    frozen(intent,{'schema':SCHEMA,'input':ref(path),'output':str(target)})
    pending['funding_confirmation']=ref(intent);atomic_json(paths['state'].parent/'pending_write.json',pending)
    return [service.python,str(Path(__file__)),'--input',str(path),'--output',str(target)]


def script(c):
    return '(async()=>{'+checked_text(c['adapter'])+'\nconst c='+json.dumps(c,ensure_ascii=False)+''';
const handler=String(window.dialogArr?.['多项目推荐报错']?.['继续保存']||'');
if(!handler.includes("$9eed298d9fe52ffc5d3ca42a1a325ac5|#0-userinfo.userid#,#0-dialog_buttonNameParams#"))throw Error('FUNDING_CONFIRM_NATIVE_HANDLER_CHANGED');
const prepared=(await reimbursementFundingBuild(c)).report;
for(const key of ['bill','original','changes','candidates','definition_sha256'])if(JSON.stringify(prepared[key])!==JSON.stringify(c.original_prepared[key]))throw Error('FUNDING_CONFIRM_SCOPE_CHANGED:'+key);
const requests=[],http=createReimbursementHttp(c.expected_userid,{prefix:'FUNDING_CONFIRM',requests,timeout:15000,allowed:['procedure','definition']});
const {data:context,set}=http.contextCopy();
set('61-serialno',c.serial);set('0-g0Serialno',c.serial);set('61-ismulti_proj','N');
for(const entry of c.prior_responses){
 const keys=[...entry.text.matchAll(/(?:local\\(|;)([^():;]+):/g)].map(m=>m[1]);
 if(keys.some(k=>!(/^(?:242|243)-[A-Za-z0-9_.]+$/i.test(k)||/^61-(?!serialno$)[A-Za-z0-9_.]+$/i.test(k))))throw Error('FUNDING_CONFIRM_PRIOR_CONTEXT');
 ReimbursementNativeProtocol.applyResponse(entry.text,context,keys);
}
set('0-dialog_buttonNameParams',c.parameter);
const response=await http.post('common_callProc.action',{procName:'$9eed298d9fe52ffc5d3ca42a1a325ac5',userData:JSON.stringify(context),projid:'WF_YBX',idx:0},'text');
if(response!=='passlocal(dialogResult:pass)')return{ok:false,action:'funding-warning-confirm',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,confirmation_dispatched:true,confirmation_received:false,school_response:response,requests,requires_independent_readback:true,error:'FUNDING_CONFIRM_RESPONSE_REJECTED'};
ReimbursementNativeProtocol.applyResponse(response,context,['dialogResult']);
const main=await http.post('loadDefinition.action?type=W',{winno:'41',projid:'WF_YBX'});
if(JSON.stringify(main.wins.find(w=>String(w.winno)==='41')?.beforeLoadProcs)!==JSON.stringify(['`$f4d49885b898048c118d6c420973cc8b:#0-userinfo.userid#;#61-serialno#']))throw Error('FUNDING_CONFIRM_RETURN_DEFINITION_CHANGED');
const returnResponse=await http.post('common_callProc.action',{procName:'$f4d49885b898048c118d6c420973cc8b',userData:JSON.stringify(context),projid:'WF_YBX'},'text');
return{ok:true,action:'funding-warning-confirm',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,confirmation_dispatched:true,confirmation_received:true,persistent_funding_verified:false,response,return_response:returnResponse,requests,requires_independent_readback:true};
})()'''


def config(path):
    c=read(path);checked(c['case_authority']);checked(c['original_input'])
    original=checked(c['warning']);warning(original,c['authority'])
    c['original_prepared']=checked(c['original_plan'])['result']
    c['prior_responses']=original['result']['responses'][:-1]
    return c


def run(path,output):
    import subprocess
    from registered_page_owner import RegisteredPageOwner
    c=config(path);target=output.with_suffix('.js')
    with target.open('x',encoding='utf-8') as handle:handle.write(script(c))
    RegisteredPageOwner.before_child_dispatch(c['tab_id'])
    subprocess.run([sys.executable,str(ROOT/'tools/edge_runtime.py'),str(target),'--output',str(output),'--tab-id',c['tab_id'],'--operation-kind','write','--quiet'],check=False)
    return 0 if output.exists() and read(output).get('result',{}).get('ok') else 2


def verify(previous,readback):
    intent=checked(previous['funding_confirmation'])
    if intent.get('schema')!=SCHEMA:raise ValueError('旧预算确认须按旧回执核对，不重发')
    checked(intent['input']);c=config(intent['input']['path']);output=intent['output']
    if previous.get('funding_confirmation_recovery'):
        recovery=checked(previous['funding_confirmation_recovery'])
        if recovery['input']!=intent['input'] or not rejected_before_injection(checked(recovery['original'])):raise ValueError('确认首次派发恢复依据不符')
        output=recovery['output']
    result=read(output);r=result.get('result',{})
    if(result.get('phase')!='script_completed' or result.get('tab_id')!=c['tab_id']
       or sha(result['script'])!=result.get('source_sha256') or Path(result['script']).read_text()!=script(c)
       or r.get('confirmation_dispatched')is not True or r.get('confirmation_received')is not True
       or any(r.get(k)!=c[k]for k in ['case_id','serial','expected_userid'])
       or datetime.fromisoformat(readback['dispatch_intent_at_utc'])<=datetime.fromisoformat(result['executed_at_utc'])):
        raise ValueError('原预算确认尚未完成独立回读')
    return {'budget_warning_user_confirmed':True,'confirmation_receipt':ref(Path(output))}


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--input',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args();raise SystemExit(run(args.input,args.output))
