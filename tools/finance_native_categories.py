"""科目整组改类的持久回读；只从冻结表单推导允许变化。"""
import json
import re
from pathlib import Path
from finance_native_stage import validate_plan
from finance_frozen_recovery import frozen_text, original_script

def verify_categories_ack(c,plan,saved,read,outcome):
    observed=read.get('result',{});validate_plan(c,observed)
    if outcome not in {'saved','not_applied','needs_correction'}:raise ValueError('分类登记完整保存、已核实的部分保存或已证实未应用')
    adapter=Path(saved['script']).parent/'native-stage-adapter.js'
    # 早期分类回执只量化整个派发文件。下面仍校验整个包装和原计划。
    source=frozen_text(adapter,c['adapter_sha256']) if c.get('adapter_sha256') else adapter.read_text()
    expected={k:plan[k]for k in ['original','changes','definition_sha256']}
    script='(async()=>{\n'+source+'\nreturn await reimbursementCategoriesSave('+json.dumps({**c,'expected_plan':expected},ensure_ascii=False)+');\n})()'
    original_script(saved,script,error='分类原保存源码或计划漂移')
    if read.get('tab_id')!=c['tab_id']:raise ValueError('分类独立回读来源不符')
    code=frozen_text(read['script'],read.get('source_sha256'),error='分类独立回读来源不符');prefix='(async()=>{\n'+source+'\nreturn await reimbursementCategoriesPrepare('
    if not code.startswith(prefix)or not code.endswith(');\n})()'):raise ValueError('不是固定分类HTTP回读')
    reader=json.loads(code[len(prefix):-len(');\n})()')])
    for key in ['case_id','serial','expected_userid','expected_amount','tab_id','expense_categories','funding','funding_policy','categories_contract','amount_contract','submission_contract','basic_contracts','used_contracts']:
        if reader.get(key)!=c[key]:raise ValueError('分类回读冻结来源漂移：'+key)
    if reader.get('category_claim_amounts') != c.get('category_claim_amounts'):
        raise ValueError('分类独立回读的逐票实报额来源不同')
    before=plan['original'];after=observed['original']
    if outcome=='not_applied':
        result=saved.get('result',{})
        # 旧适配器在首个不同分类的初始化响应解析处退出。完整独立回读
        # 必须与保存前逐字段一致，不能凭错误码或金额相等释放原pending。
        unchanged=[]
        for item in c['expense_categories']:
            row=next((r for r in before['categories'] if r['group']==item['group'] and (not item.get('group_key') or r['group_key']==item['group_key'])),None)
            if row is None:raise ValueError('原分类来源不唯一')
            if row['subject']!=item['subject'] or row['subject_name']!=item['subject_name']:break
            unchanged.append({'group_key':row['group_key'],'no_change':True})
        requests=result.get('requests',[])
        legacy=(result.get('error')=='NATIVE_PROTOCOL_LOCAL_KEY' and
                'ReimbursementNativeProtocol.response(raw,[]).accepted'in source and
                "await execute({check_func:'',procs:win.beforeLoadProcs},context);"in source)
        scoped=(result.get('error')=='CATEGORIES_API_LOCAL_SCOPE' and result.get('failed_phase')=='initialize' and
                result.get('native_responses')==[] and isinstance(result.get('native_response'),str) and
                result['native_response'].startswith('passlocal(') and
                "phase='initialize';await execute({check_func:'',procs:win.beforeLoadProcs},context);"in source and
                "throw Error('CATEGORIES_API_LOCAL_SCOPE');keys.push(key);"in source)
        selection=(result.get('error')=='CATEGORIES_API_SELECTION_NOT_READ_BACK' and
                   result.get('failed_phase')=='select' and result.get('native_response')is None and
                   [r.get('phase')for r in result.get('native_responses',[])]==['initialize','select'] and
                   all(r.get('status')in {'pass','success'}for r in result.get('native_responses',[])) and
                   "throw Error('CATEGORIES_API_SELECTION_NOT_READ_BACK');\n      phase='save';await execute("in source)
        group_guard = (result.get('error') == 'CATEGORIES_API_COMPLETE_GROUP_CHANGED'
                       and result.get('failed_phase') == 'initialize' and result.get('native_response') is None
                       and [resp.get('phase') for resp in result.get('native_responses', [])] == ['initialize']
                       and result['native_responses'][0].get('status') in {'pass', 'success'}
                       and "throw Error('CATEGORIES_API_COMPLETE_GROUP_CHANGED')" in source)
        endpoints=['loadDefinition.action','commonUpdate_responseButtonEvent.action']
        if group_guard:
            endpoints=['loadDefinition.action','common_callProc.action','commonQuery_doQuery.action']
        if selection:endpoints+=['commonQuery_doQuery.action','commonUpdate_responseButtonEvent.action','commonQuery_doQuery.action']
        if (before!=after or observed['changes']!=plan['changes'] or result.get('ok')is not False
                or result.get('state')!='unknown_save_readback_required' or not (legacy or scoped or selection or group_guard)
                or result.get('save_dispatched')is not True or result.get('system_write')is not True
                or result.get('completed')!=unchanged or len(unchanged)>=len(c['expense_categories'])
                or [r.get('endpoint')for r in requests]!=endpoints
                or any(r.get('status')!='received' for r in requests)):
            raise ValueError('分类未变或初始化已结束的证明不完整，保留原pending')
        return {'stage':'categories','outcome':'not_applied','independent_http_readback':True,
                'original_unchanged':True,'completed_initialization_response_unparsed':not selection and not group_guard,
                **({'candidate_guard_before_selection':True} if group_guard else {}),
                'completed_selection_no_persistent_change':selection,'financial_amount_changed':False}
    result = saved.get('result', {})
    partial = outcome == 'needs_correction'
    changes = plan['changes']
    target_missing = partial and result.get('error') == 'CATEGORIES_API_TARGET_NOT_UNIQUE'
    if target_missing:
        # 下一组在学校候选中找不到唯一目标：此前各组初始化/选择/保存均成功，须是原配置的连续前缀。
        completed = result.get('completed', []); n = len(completed)
        responses = result.get('native_responses', []); requests = result.get('requests', [])
        if (result.get('ok') is not False or result.get('failed_phase') != 'initialize'
                or result.get('native_response') is not None or result.get('state') != 'unknown_save_readback_required'
                or result.get('save_dispatched') is not True or result.get('system_write') is not True
                or not 0 < n < len(c['expense_categories']) or len(requests) != 1 + 5*n + 2
                or any(r.get('status') != 'received' for r in requests)
                or [r.get('phase') for r in responses] != ['initialize', 'select', 'save']*n + ['initialize']
                or any(r.get('status') not in {'pass', 'success'} for r in responses)
                or "if(target.length!==1)throw Error('CATEGORIES_API_TARGET_NOT_UNIQUE');" not in source
                or "phase='select';await execute(" not in source):
            raise ValueError('部分改类须明确目标缺失、此前各步成功及完整独立持久回读')
        effective = {}; completed_keys = []
        for item, done in zip(c['expense_categories'][:n], completed):
            hits = [r for r in before['categories'] if r['group'] == item['group'] and (not item.get('group_key') or r['group_key'] == item['group_key'])]
            if len(hits) != 1 or done != {'group_key': hits[0]['group_key'], 'subject': item['subject']}:
                raise ValueError('部分完成不是原配置的连续前缀')
            effective[hits[0]['group_key']] = changes[hits[0]['group_key']]; completed_keys.append(hits[0]['group_key'])
        changes = effective
    elif partial:
        completed = result.get('completed', [])
        intended = c['expense_categories']
        if (result.get('state') != 'unknown_save_readback_required' or result.get('ok') is not False
                or result.get('failed_phase') != 'initialize' or result.get('save_dispatched') is not True
                or result.get('system_write') is not True or not 0 < len(completed) < len(intended)
                or result.get('error') != 'CATEGORIES_API_REQUEST_UNKNOWN:common_callProc.action:timeout:http=0:ready=0:text=timeout'
                or 'reimbursementCategorySavedGroups(p.original, observed.original' not in source):
            raise ValueError('分类部分保存须能定位到下一组初始化中断')
        completed_keys = []
        changed_count = 0
        for item, event in zip(intended, completed):
            key = item['group_key']
            if event == {'group_key': key, 'subject': item['subject']}:
                changed_count += 1
            elif event != {'group_key': key, 'no_change': True}:
                raise ValueError('已保存分类的顺序与计划不符')
            completed_keys.append(key)
        native = result.get('native_responses', [])
        requests = result.get('requests', [])
        if (not changed_count or [v.get('phase') for v in native] != ['initialize', 'select', 'save'] * changed_count
                or any(v.get('status') not in {'pass','success'} for v in native)
                or not requests or requests[-1].get('endpoint') != 'common_callProc.action'
                or requests[-1].get('status') != 'unknown' or requests[-1].get('http_status') != 0
                or requests[-1].get('ready_state') != 0 or requests[-1].get('status_text') != 'timeout'
                or any(req.get('status') != 'received' for req in requests[:-1])):
            raise ValueError('分类分组响应不完整')
        changes = {key: changes[key] for key in completed_keys}
    recovered_selection=False
    if not partial and saved.get('result',{}).get('ok')is not True:
        result=saved.get('result',{});requests=result.get('requests',[])
        match=re.fullmatch(r'passlocal\(61-xtype:([^;:]+)\)',str(result.get('native_response','')))
        parts=match[1].split('&') if match else []
        target=plan['changes'].get(parts[0],{}) if len(parts)==4 else {}
        origin=next((r for r in before['categories'] if len(parts)==4 and r['group_key']==parts[0]),{})
        if (result.get('failed_phase')!='select' or result.get('error')!='CATEGORIES_API_LOCAL_SCOPE' or
                result.get('state')!='unknown_save_readback_required' or result.get('save_dispatched')is not True or result.get('system_write')is not True or
                len(parts)!=4 or parts[1].strip()!=target.get('subject') or parts[2]!=origin.get('project') or parts[3] not in ('',origin.get('budget')) or
                not result.get('native_responses') or any(r.get('phase')!='initialize' or r.get('status')!='pass' for r in result['native_responses']) or
                any(r.get('status')!='received'for r in requests) or
                [r.get('endpoint')for r in requests]!=['loadDefinition.action','commonUpdate_responseButtonEvent.action','commonQuery_doQuery.action','commonUpdate_responseButtonEvent.action'] or
                "phase='select';await execute("not in source):
            raise ValueError('分类saved须原任务成功，或已结束的原生选择成功响应与完整持久回读')
        recovered_selection=True
    for key in ['bill','basic','invoices']:
        if before[key]!=after[key]:raise ValueError('分类改变其他单据、人员或票据字段：'+key)
    if len(before['categories'])!=len(after['categories']):raise ValueError('分类分组集合改变')
    for row in before['categories']:
        hits=[r for r in after['categories']if r['group_key']==row['group_key']]
        if len(hits)!=1:raise ValueError('分类缺少唯一原分组')
        target={**row,**changes.get(row['group_key'],{})}
        if {k:v for k,v in hits[0].items()if k!='parameters'}!={k:v for k,v in target.items()if k!='parameters'}:raise ValueError('分类科目、名称、经费或未改分组不符')
        parts=hits[0]['parameters'].split('&')
        if len(parts)!=4 or parts[0]!=target['group_key']or parts[1].strip()!=target['subject']or parts[2:]!=[target['project'],target['budget']]:raise ValueError('分类原生参数归属不符')
    return {'stage':'categories','outcome':outcome,'independent_http_readback':True,'groups':len(changes),'financial_amount_changed':False,
            'completed_native_selection_readback':recovered_selection,
            **({'full_save_verified':False,'completed_group_keys':completed_keys,'repair_required':True,
                  'partial_saved':True,'remaining_groups':len(c['expense_categories'])-len(changes)} if partial else {})}
