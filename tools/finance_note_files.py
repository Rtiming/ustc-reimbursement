"""同案补充附件：原件SHA、原pending、一次保存和独立原字节回读。"""
from __future__ import annotations
import argparse,base64,hashlib,json,os,re,sys
from datetime import datetime
from pathlib import Path
from finance_native_create import read,ref,checked,checked_text,frozen,sha
from finance_supplement import browser,script_text
ROOT=Path(__file__).resolve().parents[1]
SCHEMA='ustc-note-files-v1'


def rebuild_reuse(service,cid,paths,source,files,who):
    """同费用重做只复用原案已独立核字节的附件；不重传未知上传。"""
    if not isinstance(source,dict)or set(source)!={'case_id','job_id'}:raise ValueError('复用来源须原案及已核附件任务')
    authority_ref=read(paths['case']).get('material_context',{}).get('rebuild_source');authority=checked(authority_ref)
    if(authority.get('case_id')!=cid or authority.get('source_case')!=source['case_id']or source['case_id']==cid
       or authority.get('same_expenses_reused')is not True or not authority.get('user_cancellation_confirmation')):raise ValueError('缺同费用撤单重做依据')
    _,oldpaths=service.resolve(source['case_id']);oldform=read(oldpaths['form'])
    if(oldform.get('serial')!=authority.get('former_serial')or oldform.get('amount')!=read(paths['form']).get('amount')):raise ValueError('重做原单或总额不一致')
    old=service.job_folder(source['case_id'],source['job_id']);q=read(old/'request.json');ack=read(old/'operator_readback_ack.json')
    proof=ack.get('native_note_files_readback',{});config=checked(ack['verification']['input'])
    if(q.get('operation')!='invoice'or q.get('parameters',{}).get('action')!='attachments-save'
       or ack.get('status')!='operator_readback_recorded'or ack.get('outcome')!='saved'or proof.get('outcome')!='saved'
       or config.get('expected_userid')!=who or config.get('case_id')!=source['case_id']or config.get('serial')!=oldform['serial']
       or proof.get('case_id')!=source['case_id']or proof.get('serial')!=oldform['serial']or proof.get('independent_http_readback')is not True
       or config.get('source_files')!=files or [f.get('meta')for f in proof.get('files',[])]!=files
       or any(f.get('verified')is not True or f.get('sha256')!=f['meta']['sha256']or sha(f['meta']['path'])!=f['sha256']
              or not re.fullmatch(r'[A-Fa-f0-9]{32}',f.get('filecode',''))for f in proof['files'])):raise ValueError('原案附件完整回执、账号或原字节未匹配')
    return {'existing_files':[{'meta':f['meta'],'filecode':f['filecode']}for f in proof['files']],
            'reuse_authority':ref(old/'operator_readback_ack.json'),'rebuild_authority':authority_ref}


def source_files(service,cid,paths):
    case=read(paths['case']);binding=case.get('material_context',{}).get('other_attachments_manifest')
    if not isinstance(binding,dict):raise ValueError('先登记本案非发票辅助材料清单及SHA')
    manifest_path=Path(binding['path']).resolve();service.material_path(str(manifest_path.parent))
    if manifest_path.suffix!='.json'or not manifest_path.is_file()or manifest_path.stat().st_size>2097152:raise ValueError('辅助材料清单须材料根内有界JSON')
    manifest=checked(binding)
    if manifest.get('schema')!='ustc-other-attachments-v1'or manifest.get('case_id')!=cid or not 1<=len(manifest.get('files',[]))<=25:raise ValueError('辅助材料清单须同案1至25个明确文件')
    invoice_sha={f['sha256']for f in read(paths['invoices']).get('original_files',[])}
    seen=set();files=[]
    for item in manifest['files']:
        p=service.material_path(item['path']);name=item['name']
        if(p.suffix.lower()not in {'.pdf','.jpg','.jpeg','.png','.ofd'}or Path(name).suffix.lower()!=p.suffix.lower()or re.search(r'[&|\r\n]',name)
           or not 0<p.stat().st_size<=5*1024*1024 or sha(p)!=item['sha256']or item['size']!=p.stat().st_size
           or item['sha256']in invoice_sha|seen):raise ValueError('附件须为已核辅助材料，不能重复上传本案已作发票的原件')
        if item.get('original'):
            service.material_path(item['original']['path']);checked_text(item['original']) if Path(item['original']['path']).suffix=='.txt' else None
            if sha(item['original']['path'])!=item['original']['sha256']or item['original']['sha256']in invoice_sha:raise ValueError('转换来源SHA变化或原件已作发票')
        seen.add(item['sha256']);files.append({k:item[k]for k in ['path','sha256','size','name']})
    return binding,files


REPLACE_SCHEMA='ustc-attachment-replace-user-authority-v1'


def replace_reuse(service,cid,form,files,who,authority_path):
    """用户明确要求换掉本单已有补充附件：只按同案授权与新近完整只读基线，把33&33附件改为本案清单。

    授权JSON列出要换掉的原附件（文件编号、名称、SHA）及原话；基线须是本单当前附件的完整只读读取，
    且附件引用恰好等于这些原附件。保存时页面侧再核附件原值未变，变了即停。不删除学校文件服务里的原文件。
    """
    path=Path(str(authority_path)).resolve();service.material_path(str(path.parent))
    if path.suffix!='.json'or not path.is_file()or path.stat().st_size>1048576:raise ValueError('换附件依据须材料根内有界JSON')
    authority=read(path)
    if(authority.get('schema')!=REPLACE_SCHEMA or authority.get('case_id')!=cid or authority.get('serial')!=form.get('serial')
       or not str(authority.get('user_text','')).strip()or not isinstance(authority.get('replaced_files'),list)or not authority['replaced_files']
       or not re.fullmatch(r'j_[a-f0-9]{24}',str(authority.get('baseline_job_id','')))):raise ValueError('换附件须同案同单的用户授权、原话、原附件和只读基线')
    refs=[]
    for f in authority['replaced_files']:
        if(set(f)!={'filecode','name','sha256'}or not re.fullmatch(r'[A-Fa-f0-9]{32}',str(f['filecode']))or not re.fullmatch(r'[a-f0-9]{64}',str(f['sha256']))
           or re.search(r'[&|\r\n]',str(f['name']))or not Path(f['name']).suffix):raise ValueError('换下的原附件须写明文件编号、名称和SHA')
        if f['sha256']in {x['sha256']for x in files}:raise ValueError('新清单不能包含要换下的原附件')
        refs.append(f['filecode']+'&'+f['name']+'&.'+Path(f['name']).suffix.lstrip('.')+'&WF_YBX')
    base=service.job_folder(cid,authority['baseline_job_id']);request0=read(base/'request.json');baseline=read(base/'output.json');r=baseline.get('result',{})
    rows=[row for section in r.get('sections',[])if section.get('funcno')=='76'and section.get('kind')=='form'for row in section.get('rows',[])]
    if(request0.get('operation')!='business'or request0.get('execute')is not False or request0.get('parameters',{}).get('domain')!='notes'
       or baseline.get('phase')!='script_completed'or r.get('action')!='bill-read'or r.get('domain')!='notes'or r.get('complete')is not True
       or r.get('system_write')is not False or any(r.get(k)!=v for k,v in {'case_id':cid,'serial':form['serial'],'expected_userid':who}.items())
       or len(rows)!=1 or str(rows[0].get('SPEC_FILE','')).split('|')!=refs):raise ValueError('换附件须本单当前附件恰为授权列出的原附件的完整只读基线')
    executed=datetime.fromisoformat(baseline['executed_at_utc'])
    if not 0<=(datetime.now(executed.tzinfo)-executed).total_seconds()<=6*3600:raise ValueError('换附件的只读基线须是6小时内的新读取')
    authority_ref=ref(path)
    return {'attachment_ref_repair':{'expected_original':rows[0]['SPEC_FILE'],'baseline':ref(base/'output.json'),'source_save':authority_ref},
            'replace_authority':authority_ref}


def command(service,request,folder):
    p=request['parameters'];action=p.get('action');cid=request['case_id']
    if set(p)-{'action','tab_id','job_id','repair_baseline_job_id','reuse_source','replace_authority'}or not re.fullmatch(r'\d+',p.get('tab_id','')):raise ValueError('补充附件只接当前tab、原任务及已核重做来源')
    if p.get('reuse_source')and action not in {'attachments-save','attachments-resume'}:raise ValueError('重做复用仅用于保存或原进度接续')
    if p.get('replace_authority')and(action!='attachments-save'or p.get('job_id')or p.get('repair_baseline_job_id')or p.get('reuse_source')):raise ValueError('换附件只用于独立的新保存，不与原任务复用或错绑修复混用')
    if action=='attachments-resume':
        if request['execute']is not True or p.get('repair_baseline_job_id'):raise ValueError('原附件进度续传须明确执行')
        old=service.job_folder(cid,p.get('job_id'));q=read(old/'request.json');c=read(old/'note-files-input.json')
        _,paths=service.resolve(cid);pending=read(paths['state'].parent/'pending_write.json')
        if(q.get('operation')!='invoice'or q['parameters'].get('action')!='attachments-save'
           or service.result(cid,old.name)['status']in {'queued','running'}or c['tab_id']!=p['tab_id']
           or pending.get('operation')!='notes:attachments'or pending.get('output_directory')!=str(old)
           or pending.get('verification',{}).get('input')!=ref(old/'note-files-input.json')
           or (old/'output.json').exists()or(old/'output.js').exists()):raise ValueError('只接续同案原标签尚未派发最终保存的停止任务')
        from finance_http import source
        adapter=folder/'note-files-progress-adapter.js';adapter.write_text(source('notes')+'\n'+(ROOT/'tools/finance_note_files_api.js').read_text());adapter.chmod(0o600)
        reuse=rebuild_reuse(service,cid,paths,p['reuse_source'],c['source_files'],c['expected_userid'])if p.get('reuse_source')else{}
        frozen(folder/'note-files-resume-input.json',{'original_input':ref(old/'note-files-input.json'),'adapter':ref(adapter),**reuse})
        return[service.python,str(Path(__file__).resolve()),'--input',str(folder/'note-files-resume-input.json'),'--output',str(folder/'output.json'),'--resume']
    if action in {'attachments-readback','attachments-recover'}:
        if request['execute']:raise ValueError('附件恢复仅回读原保存，不重传')
        old=service.job_folder(cid,p.get('job_id'));q=read(old/'request.json');c=read(old/'note-files-input.json')
        if q.get('operation')!='invoice'or q['parameters'].get('action')!='attachments-save'or service.result(cid,old.name)['status']in {'queued','running'}or c['tab_id']!=p['tab_id']:raise ValueError('只读取本案原标签已停止的附件保存')
        frozen(folder/'original-input.json',ref(old/'note-files-input.json'))
        if action=='attachments-recover'and not(old/'output.json').exists():
            verify_preupload_failure(old,c)
            from finance_http import source
            adapter=folder/'note-files-recovery-adapter.js';adapter.write_text(source('notes')+'\n'+(ROOT/'tools/finance_note_files_api.js').read_text());adapter.chmod(0o600)
            recovery={**c,'adapter':ref(adapter),'original_input':ref(old/'note-files-input.json'),'prepared':read(old/'note-files-prepare.json')['result']}
            frozen(folder/'note-files-recovery-input.json',recovery)
            return[service.python,str(Path(__file__).resolve()),'--input',str(folder/'note-files-recovery-input.json'),'--output',str(folder/'output.json'),'--unapplied']
        if action=='attachments-recover':
            from finance_http import source
            adapter=folder/'note-files-read-adapter.js';adapter.write_text(source('notes')+'\n'+(ROOT/'tools/finance_note_files_api.js').read_text());adapter.chmod(0o600)
            recovery={**c,'adapter':ref(adapter),'original_input':ref(old/'note-files-input.json')}
            frozen(folder/'note-files-read-input.json',recovery)
            return[service.python,str(Path(__file__).resolve()),'--input',str(folder/'note-files-read-input.json'),'--output',str(folder/'output.json'),'--readback']
        return [service.python,str(Path(__file__).resolve()),'--input',str(old/'note-files-input.json'),'--output',str(folder/'output.json'),'--readback']
    if action!='attachments-save'or request['execute']is not True:raise ValueError('附件保存须明确执行')
    bundle,paths=service.resolve(cid);form=read(paths['form']);who=request.get('account_userid')or os.environ.get('REIMBURSEMENT_EXPECTED_USERID')or form.get('expected_userid')
    if not form.get('serial')or form.get('review',{}).get('workflow_started')or not re.fullmatch(r'[A-Za-z0-9]{2,40}',who or ''):raise ValueError('只办理本案明确账号的已建草稿')
    binding,files=source_files(service,cid,paths)
    reuse=rebuild_reuse(service,cid,paths,p['reuse_source'],files,who)if p.get('reuse_source')else{}
    if p.get('replace_authority'):reuse=replace_reuse(service,cid,form,files,who,p['replace_authority'])
    if reuse and (p.get('job_id')or p.get('repair_baseline_job_id')):raise ValueError('原案复用与本案保存修复不能混用')
    if p.get('repair_baseline_job_id')and not p.get('job_id'):raise ValueError('错绑修复须引用已完整保存的本案附件任务')
    if p.get('job_id'):
        old=service.job_folder(cid,p['job_id']);q=read(old/'request.json');ack=read(old/'operator_readback_ack.json');proof=ack.get('native_note_files_readback',{});saved=read(old/'output.json').get('result',{})
        if(q.get('operation')!='invoice'or q['parameters'].get('action')!='attachments-save'or q.get('execute')is not True
           or ack.get('outcome')!=('saved'if p.get('repair_baseline_job_id')else'not_applied')or ack.get('status')!='operator_readback_recorded'or proof.get('outcome')!=ack.get('outcome')
           or proof.get('uploaded_files_count')!=len(files)or [f['meta']for f in proof.get('files',[])]!=files
           or any(f.get('verified')is not True for f in proof['files'])or saved.get('ok')is not True or saved.get('save_dispatched')is not True
           or any(saved.get(k)!=v for k,v in {'case_id':cid,'serial':form['serial'],'expected_userid':who}.items())
           or [(f['meta'],f['filecode'])for f in saved['files']]!=[(f['meta'],f['filecode'])for f in proof['files']]):raise ValueError('只复用本案原保存已结束、独立确认未绑定且字节核对完整的文件')
        reuse={'existing_files':[{'meta':f['meta'],'filecode':f['filecode']}for f in proof['files']],'reuse_authority':ref(old/'operator_readback_ack.json')}
        if p.get('repair_baseline_job_id'):
            base=service.job_folder(cid,p['repair_baseline_job_id']);request0=read(base/'request.json');baseline=read(base/'output.json');r=baseline.get('result',{})
            rows=[row for section in r.get('sections',[])if section.get('funcno')=='76'and section.get('kind')=='form'for row in section.get('rows',[])]
            if(request0.get('operation')!='business'or request0.get('execute')is not False or request0.get('parameters',{}).get('domain')!='notes'
               or baseline.get('phase')!='script_completed'or r.get('action')!='bill-read'or r.get('domain')!='notes'or r.get('complete')is not True
               or r.get('system_write')is not False or any(r.get(k)!=v for k,v in {'case_id':cid,'serial':form['serial'],'expected_userid':who}.items())
               or len(rows)!=1 or rows[0].get('SPEC_FILE')!=''
               or datetime.fromisoformat(baseline['executed_at_utc'])>=datetime.fromisoformat(read(old/'output.json')['dispatch_intent_at_utc'])):raise ValueError('错绑修复仅限同案原有完整空附件基线')
            expected=saved.get('target',{}).get('t.SPEC_FILE','');keep=[f['filecode']+'&'+f['meta']['name']+'&.'+Path(f['meta']['name']).suffix.lstrip('.')+'&WF_YBX'for f in proof['files']]
            current=expected.split('|')
            if len(current)<=len(keep)or len(set(current))!=len(current)or any(current.count(value)!=1 for value in keep):raise ValueError('错绑修复须仅解除原保存回执中的多余关联，保留本案完整清单')
            reuse['attachment_ref_repair']={'expected_original':expected,'baseline':ref(base/'output.json'),'source_save':ref(old/'output.json')}
    from finance_http import source
    adapter=folder/'note-files-adapter.js';adapter.write_text(source('notes')+'\n'+(ROOT/'tools/finance_note_files_api.js').read_text());adapter.chmod(0o600)
    c={'schema':SCHEMA,'case_id':cid,'serial':form['serial'],'expected_amount':form['amount'],'expected_userid':who,'bundle':str(bundle),'tab_id':p['tab_id'],
       'form':ref(paths['form']),'case':ref(paths['case']),'source_manifest':binding,'source_files':files,'adapter':ref(adapter),'explanations':form['explanations'],
       'notes_contract':read(ROOT/'data/finance_notes_contract.json'),'contracts':read(ROOT/'data/finance_business_contracts.json')['domains']['notes'],
       'execute':True,'token':hashlib.sha256((cid+':'+request['request_id']).encode()).hexdigest(),**reuse}
    path=folder/'note-files-input.json';frozen(path,c)
    return [service.python,str(Path(__file__).resolve()),'--input',str(path),'--output',str(folder/'output.json')]


def save(path,output):
    from operator_support import bundle
    from reimburse import begin_write
    c=read(path);_,paths=bundle(c['bundle']);checked(c['form']);checked(c['case']);checked(c['source_manifest']);checked_text(c['adapter'])
    if c.get('attachment_ref_repair'):
        checked(c['attachment_ref_repair']['baseline']);checked(c['attachment_ref_repair']['source_save'])
    prepared=path.parent/'note-files-prepare.json';p=browser(c,'reimbursementNotesPrepare',prepared)['result']
    if p['bill']['t.status']!='-99'or p['bill']['t.lc_finish']!='F':raise ValueError('附件只保存至当前本人草稿')
    begin_write(paths,read(paths['form']),'notes:attachments',path.parent,{'schema':SCHEMA,'input':ref(path),'prepare':ref(prepared),'save_receipt':str(output)})
    if c.get('reuse_authority'):checked(c['reuse_authority'])
    browser(c,'reimbursementNoteFilesWrite',path.parent/'note-files-start.json',{'step':'reuse'if c.get('existing_files')else'start','prepared':p,'pending_registered':True})
    if c.get('rebuild_authority'):
        checked(c['rebuild_authority'])
        browser(c,'reimbursementNoteFilesReuseVerified',path.parent/'note-files-reuse-verified.json',{'existing_files':c['existing_files']})
    for i,f in enumerate([]if c.get('existing_files')else c['source_files']):
        raw=Path(f['path']).read_bytes()
        if hashlib.sha256(raw).hexdigest()!=f['sha256']:raise ValueError('上传前原件变化')
        for offset in range(0,len(raw),131072):
            chunk=raw[offset:offset+131072];browser(c,'reimbursementNoteFilesWrite',path.parent/f'note-files-append-{i}-{offset}.json',{'step':'append','index':i,'offset':offset,'base64':base64.b64encode(chunk).decode(),'chunk_sha256':hashlib.sha256(chunk).hexdigest(),'pending_registered':True})
        browser(c,'reimbursementNoteFilesWrite',path.parent/f'note-files-upload-{i}.json',{'step':'upload','index':i,'pending_registered':True})
    browser(c,'reimbursementNoteFilesWrite',output,{'step':'save','pending_registered':True});return 0


def resume(path,output):
    r=read(path);c=checked(r['original_input']);checked(c['form']);checked(c['case']);checked(c['source_manifest']);checked_text(c['adapter']);checked_text(r['adapter'])
    old=Path(r['original_input']['path']).parent
    if(old/'output.json').exists()or(old/'output.js').exists():raise ValueError('原最终保存已有派发意图，只允许独立回读')
    if r.get('existing_files'):
        checked(r['reuse_authority']);checked(r['rebuild_authority'])
        browser({**c,'adapter':r['adapter']},'reimbursementNoteFilesReuseVerified',path.parent/'reuse-verified.json',{'existing_files':r['existing_files']})
    progress=browser({**c,'adapter':r['adapter']},'reimbursementNoteFilesProgress',path.parent/'progress.json')['result']
    offsets=verify_resume_progress(c,progress)
    for i,offset in offsets:
        meta=c['source_files'][i];raw=Path(meta['path']).read_bytes()
        for start in range(offset,len(raw),131072):
            chunk=raw[start:start+131072]
            browser(c,'reimbursementNoteFilesWrite',path.parent/f'append-{i}-{start}.json',{'step':'append','index':i,'offset':start,'base64':base64.b64encode(chunk).decode(),'chunk_sha256':hashlib.sha256(chunk).hexdigest(),'pending_registered':True})
        browser(c,'reimbursementNoteFilesWrite',path.parent/f'upload-{i}.json',{'step':'upload','index':i,'pending_registered':True})
    browser(c,'reimbursementNoteFilesWrite',old/'output.json',{'step':'save','pending_registered':True})
    frozen(output,{'ok':True,'action':'attachments-resumed','original_input':r['original_input'],'original_save':ref(old/'output.json'),'progress':ref(path.parent/'progress.json'),'continued_files':len(offsets),'system_write':True})
    return 0


def verify_resume_progress(c,p):
    if(p.get('ok')is not True or p.get('complete')is not True or p.get('save_dispatched')is not False
       or p.get('system_write')is not False or p.get('action')!='note-files-progress'
       or any(p.get(k)!=c[k]for k in ['case_id','serial','expected_userid','token'])
       or len(p.get('files',[]))!=len(c['source_files'])):raise ValueError('原上传会话完整性未核实')
    offsets=[]
    for i,(f,meta)in enumerate(zip(p['files'],c['source_files'])):
        raw=Path(meta['path']).read_bytes();n=f.get('received')
        if(f.get('meta')!=meta or hashlib.sha256(raw).hexdigest()!=meta['sha256']or len(raw)!=meta['size']
           or type(n)is not int or not 0<=n<=len(raw)):raise ValueError('原上传来源或偏移变化')
        if f.get('phase')=='upload_received':
            if(n!=len(raw)or not re.fullmatch(r'[a-fA-F0-9]{32}',f.get('filecode',''))or f.get('verified')is not True or f.get('sha256')!=meta['sha256']):raise ValueError('已上传文件必须先独立下载核字节')
        elif f.get('phase')in {'staging','staged'}and not f.get('filecode'):
            if(f.get('prefix_sha256')!=hashlib.sha256(raw[:n]).hexdigest()or (f['phase']=='staged')!=(n==len(raw))):raise ValueError('原内存片段与本地来源不一致')
            offsets.append((i,n))
        else:raise ValueError('未知上传状态不得重新上传')
    return offsets


def readback(path,output):
    c=read(path);checked(c['form']);checked(c['case']);checked(c['source_manifest']);saved_path=Path(c['original_input']['path']).parent/'output.json'if c.get('original_input')else path.parent/'output.json';saved=read(saved_path);proof=None
    if saved.get('phase')!='script_completed':
        from finance_backend import assert_original_transport
        from edge_runtime import browser_lock,read_marker
        assert_original_transport(saved)
        with browser_lock():body=read_marker(saved['result_marker'],c['tab_id'],timeout=45)
        recovered={**saved,'phase':'script_completed','result':body,'original_marker_recovery':{**ref(saved_path),'script_reexecuted':False}}
        rp=Path(output).parent/'original-save-marker.json';frozen(rp,recovered);proof=ref(rp);saved=recovered
    result=browser(c,'reimbursementNoteFilesRead',output,{'original_save':saved['result']})
    if proof:
        result['original_save_recovery']=proof;Path(output).write_text(json.dumps(result,ensure_ascii=False,indent=2))
    if c.get('original_input'):
        result['read_input']=ref(path);Path(output).write_text(json.dumps(result,ensure_ascii=False,indent=2))
    return 0


def verify_preupload_failure(folder,c):
    failure=folder/'note-files-upload-0.json'
    if(folder/'output.json').exists()or sorted(p.name for p in folder.glob('note-files-upload-*.json'))!=['note-files-upload-0.json']:
        raise ValueError('仅恢复首次上传配置检查明确失败且尚无保存的原任务')
    r=read(failure)
    if(r.get('phase')!='script_completed'or r.get('result')!={'ok':False,'error':'HTTP_ADAPTER_CONFIGURATION'}
       or "allowed:[]"not in checked_text(c['adapter'])or not matches_browser_source(r,script_text(c,'reimbursementNoteFilesWrite',{'step':'upload','index':0,'pending_registered':True}))):
        raise ValueError('原脚本未明确证明在第一份上传前拒绝')


def matches_browser_source(receipt, expected):
    # edge_runtime reads text using universal newlines and hashes the dispatched UTF-8 bytes.
    source = Path(receipt['script']).read_text(encoding='utf-8')
    encoded = source.encode('utf-8')
    return (source == expected and hashlib.sha256(encoded).hexdigest() == receipt.get('source_sha256')
            and receipt.get('source_bytes', len(encoded)) == len(encoded))


def attachment_target(saved):
    target=dict(saved.get('target')or{});original=saved.get('native_save',{}).get('original',{})
    if('t.preticket'in original and original['t.preticket']==original.get('t.SPEC_FILE')and target.get('t.SPEC_FILE')!=original.get('t.SPEC_FILE')):
        target['t.preticket']=target['t.SPEC_FILE']
    return target


def verify_ack(paths,previous,envelope,outcome):
    v=previous['verification'];c=checked(v['input']);checked(c['form']);checked(c['case']);checked(c['source_manifest']);checked_text(c['adapter'])
    if outcome=='not_applied'and not Path(v['save_receipt']).exists():
        verify_preupload_failure(Path(previous['output_directory']),c)
        rc=checked(envelope['unapplied_input']);r=envelope.get('result',{})
        if(rc.get('original_input')!=v['input']or any(rc[k]!=c[k]for k in ['case_id','serial','expected_userid','source_files','token'])
           or envelope.get('phase')!='script_completed'or r.get('action')!='note-files-unapplied'or r.get('ok')is not True
           or r.get('complete')is not True or r.get('no_upload_dispatched')is not True or r.get('system_write')is not False or r.get('save_dispatched')is not False
           or any(r.get(k)!=c[k]for k in ['case_id','serial','expected_userid'])or not matches_browser_source(envelope,script_text(rc,'reimbursementNoteFilesUnapplied'))):raise ValueError('上传前拒绝与新的独立现场未闭合')
        return{'schema':SCHEMA,'case_id':c['case_id'],'serial':c['serial'],'outcome':'not_applied','count':0,'files':[],'independent_http_readback':True}
    saved=read(v['save_receipt'])
    reader_c=c
    if envelope.get('read_input'):
        reader_c=checked(envelope['read_input'])
        if reader_c.get('original_input')!=v['input']or{key:value for key,value in reader_c.items()if key not in {'adapter','original_input'}}!={key:value for key,value in c.items()if key!='adapter'}:raise ValueError('独立读取修复输入与原任务不一致')
    if envelope.get('original_save_recovery'):
        recovered=checked(envelope['original_save_recovery']);binding=recovered.get('original_marker_recovery',{})
        if binding.get('path')!=v['save_receipt']or binding.get('sha256')!=sha(v['save_receipt'])or binding.get('script_reexecuted')is not False:raise ValueError('原附件marker恢复未闭合')
        saved=recovered
    s=saved.get('result',{});r=envelope.get('result',{})
    target=attachment_target(s);original=s.get('native_save',{}).get('original',{})
    if(previous.get('operation')!='notes:attachments'or outcome not in {'saved','not_applied'}or c['schema']!=SCHEMA
       or any(previous.get(k)!=c[k]for k in ['case_id','serial'])or saved.get('phase')!='script_completed'or s.get('ok')is not True
       or s.get('save_dispatched')is not True or s.get('native_save',{}).get('ok')is not True
       or envelope.get('phase')!='script_completed'or r.get('ok')is not True or r.get('complete')is not True or r.get('action')!='note-files-readback'
       or r.get('system_write')is not False or any(r.get(k)!=c[k]for k in ['case_id','serial','expected_userid'])or r.get('original')!=(original if outcome=='not_applied'else target)
       or len(r.get('files',[]))!=len(c['source_files'])or any(f.get('verified')is not True for f in r['files'])):raise ValueError('附件保存与完整独立回读未闭合')
    if datetime.fromisoformat(envelope['dispatch_intent_at_utc'])<=datetime.fromisoformat(saved.get('executed_at_utc')or saved['dispatch_intent_at_utc']):raise ValueError('独立回读须晚于保存完成')
    for file,original in zip(r['files'],c['source_files']):
        if file['meta']!=original or file['sha256']!=original['sha256']or sha(original['path'])!=original['sha256']:raise ValueError('附件原字节回读不一致')
        if file.get('downloaded_at_utc')and datetime.fromisoformat(file['downloaded_at_utc'].replace('Z','+00:00'))<=datetime.fromisoformat(saved.get('executed_at_utc')or saved['dispatch_intent_at_utc']):raise ValueError('附件字节核验必须晚于原保存结束')
    for source,method,extra,config in [(saved,'reimbursementNoteFilesWrite',{'step':'save','pending_registered':True},c),(envelope,'reimbursementNoteFilesRead',{'original_save':s},reader_c)]:
        if not matches_browser_source(source,script_text(config,method,extra)):raise ValueError('附件读写源码变化')
    return {'schema':SCHEMA,'case_id':c['case_id'],'serial':c['serial'],'outcome':outcome,'count':len(r['files'])if outcome=='saved'else 0,'uploaded_files_count':len(r['files']),'files':r['files'],'save_receipt':ref(v['save_receipt']),'independent_http_readback':True}


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--input',type=Path,required=True);p.add_argument('--output',type=Path,required=True);p.add_argument('--readback',action='store_true');p.add_argument('--unapplied',action='store_true');p.add_argument('--resume',action='store_true');a=p.parse_args()
    if a.resume:raise SystemExit(resume(a.input,a.output))
    if a.unapplied:
        c=read(a.input);result=browser(c,'reimbursementNoteFilesUnapplied',a.output);result['unapplied_input']=ref(a.input);a.output.write_text(json.dumps(result,ensure_ascii=False,indent=2));raise SystemExit(0)
    raise SystemExit(readback(a.input,a.output)if a.readback else save(a.input,a.output))
