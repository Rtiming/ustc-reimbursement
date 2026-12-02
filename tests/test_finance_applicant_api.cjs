const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),crypto=require('node:crypto'),path=require('node:path');
const root=path.join(__dirname,'../tools'),source=['finance_page_contract.js','finance_native_protocol.js','finance_native_form.js','finance_applicant_api.js'].map(f=>fs.readFileSync(path.join(root,f),'utf8')).join('\n');
const hash=s=>crypto.createHash('sha256').update(s).digest('hex');
const canon=v=>Array.isArray(v)?v.map(canon):v&&typeof v==='object'?Object.fromEntries(Object.keys(v).sort().map(k=>[k,canon(v[k])])):v;
async function run(mode='ok',op='agree'){
 const requests=[],sent=[],state={node:'508',status:'-2'};function handler(){}
 const row={'t.serial_no':'123','t.basetable_key':'123','t.node_id':'508','t.wfname':'YBX_LC','t.wf_name':'YBX_LC','t.uni_key':'789','t.nodecnt':'1','t.collab_ord':'none','t.isNeedCollab':'F','t.signtype':'no','t.curr_mans':'TEST001 - Test','t.node_name1':'申请人/审批(TEST001 - Test)','t.remark':'Purpose','t.amount':'10.00'};
 const rejectBtn={btnguid:'021A49D609EF44ABA8264E1771C03D63',caption:'拒绝',check_func:'`$'+'c'.repeat(32)+':#61-wf_name#;#61-uni_key#;#61-spinfo_serialno#;#61-node_id#;#0-userinfo.userid#',procs:['`$'+'d'.repeat(32)+':#109-t.remark#;#109-t.fj#;#61-wf_name#;#61-uni_key#;#61-spinfo_serialno#;#0-userinfo.username#;#0-userinfo.userid#'],wf_enabled:true,wf_state:'reject'};
 const d={wins:[{winno:76,func_btns:[rejectBtn]}],funcs:[{funcno:'105',tablenames:'@{ybx_query_pc_package.wfplc_query_approval_v1:#514-t.serial_no#}',colModel:Object.keys(row).map(name=>({name}))}],funcMap:{},actMap:{}};
 const contract={button:{check_func:'`$'+'a'.repeat(32)+':#109-t.remark#',procs:['`$'+'b'.repeat(32)+':#61-serialno#']},reject_button:mode==='reject_button_drift'?{...rejectBtn,caption:'改名'}:rejectBtn,applicant_definition_sha256:hash(JSON.stringify(canon(d))),list_definition_sha256:hash(JSON.stringify(canon(d)))};
 for(const k of ['verification_guard','agreement_guard','reject_guard','generate_command','open_sign','pdf_compensation','button_engine','after_lc_agree','after_lc_agree_bxpdf'])contract[k+'_sha256']=hash(String(handler));
 if(mode==='definition_drift')contract.list_definition_sha256='bad';
 if(mode==='reject_guard_drift')contract.reject_guard_sha256='bad';
 if(mode==='other_owner')row['t.curr_mans']='OTHER - Person';if(mode==='signature')row['t.signtype']='force';if(mode==='amount')row['t.amount']='11.00';if(mode==='collaborator')row['t.collab_ord']='other';
 const plan=op==='reject'
  ?{summary:'Purpose',approval_opinion:'拒绝',applicant_reject_authorized:mode!=='unauthorized',reject_reason:mode==='bad_reason'?'bad;reason':'退回修改附件与证明人'}
  :{summary:'Purpose',approval_opinion:'同意',applicant_agreement_authorized:mode!=='unauthorized'};
 const config={case_id:'fixture',serial:'123',expected_amount:'10.00',expected_userid:'TEST001',action:op==='reject'?'applicant-reject':'applicant-agree',plan,applicant_contract:contract,pending_registered:true};
 const http={guard(){},contextCopy(){const data={'0-USERINFO.USERNAME':'Test','0-USERINFO.USERID':'TEST001','0-LC_REMARK_MOD':mode==='sd_mode'?'SD':'NORMAL'};return{data,set:(k,v)=>{data[(k.startsWith('0-')?'':'WF_YBX$')+k.toUpperCase()]=v;},get:k=>data[(k.startsWith('0-')?'':'WF_YBX$')+k.toUpperCase()]};},async post(url,data){requests.push(url);
  if(url.startsWith('loadDefinition'))return d;
  if(url.startsWith('commonQuery_'))return{records:1,total:1,page:1,rows:[{cell:Object.values(row)}]};
  if(url==='ybxPrint_yb4PrintHtml.action')return mode==='document_not_ready'?'error:pending next approver':'OK';
  if(url==='MainOperateAction_updateLcRedis.action')return'OK';
  if(url==='activation_ifsend.action')return{status:mode==='sms'?'wyz':'yyz'};
  if(url==='MainOperateAction_approveCheck.action')return{status:mode==='check_reject'?'error':'success'};
  if(url==='MainOperateAction_approveSealReq.action')return{status:mode==='seal'?'sealSuccess':'sealPass'};
  if(url==='workflow_getSecretaryDef.action')return{code:'success',data:[]};
  if(url==='wfNew_getCollabStatus.action')return mode==='collab_reject'?'no':'ok';
  if(url==='commonUpdate_responseButtonEvent.action'){sent.push(data);if(mode==='unknown')throw Error('TIMEOUT');if(op==='reject'){state.node='578';state.status='-3';}else{state.node='510';}return'pass';}
  throw Error('Unexpected endpoint:'+url);
 }};
 const history=()=>{
  const comment=state.node==='508'?'':op==='reject'?'拒绝：退回修改附件与证明人':'同意';
  const applicant={'t.node_id':'508','t.node_name':'预约流程-申请人','t.appinfo':state.node==='508'?'TEST001-Test':'-','t.operator':state.node==='508'?'':'TEST001','t.op_comment':comment,'t.op_date':'2026-11-06 12:00:01'};
  const start={'t.node_id':'513','t.node_name':'预约流程-起点活动','t.operator':'TEST001','t.op_comment':'申请人提交申请','t.op_date':'2026-11-06 12:00:00'};
  const rows=[...(state.node==='508'||op==='reject'?[]:[{'t.node_id':'510','t.node_name':'Next approver','t.appinfo':'OTHER-Person','t.operator':'','t.op_date':'2026-11-06 12:00:02'}]),applicant,start];
  if(mode==='returned_original')rows.push({...applicant,'t.operator':'TEST001','t.appinfo':'-','t.op_comment':'同意','t.op_date':'2026-11-05 12:00:01'},{...start,'t.op_date':'2026-11-05 12:00:00'});
  if(mode==='missing_cycle_start')rows.pop();
  if(mode==='other_cycle_owner')start['t.operator']='OTHER';
  if(mode==='ambiguous_cycle_start')rows.push({...start});
  if(mode==='unordered_history')start['t.op_date']='2026-11-07 12:00:00';
  if(mode==='duplicate_current_applicant')rows.splice(1,0,{...applicant});
  return rows;
 };
 const context={crypto:crypto.webcrypto,TextEncoder,performance,Date,window:{jQuery:{page:{btn:{generateCmd:handler}},openSign:handler,button:{btnClickFunc:handler}},before_sp_yzm:handler,before_lc_agree:handler,before_lc_reject:handler,lcpdf_blnew:handler,after_lc_agree:handler,after_lc_agree_bxpdf:handler},createReimbursementHttp:()=>http,ReimbursementHttpReadScope:{run:(_,f)=>f()},ReimbursementHttpValues:{decode:String,moneyCents:v=>Math.round(Number(v)*100)},reimbursementBusinessApi:async()=>({complete:true,bill:{'t.serial_no':'123','t.basetable_key':'123','t.status':state.status,'t.node_id':mode==='stale_list'?'508':state.node,'t.wf_name':'YBX_LC','t.uni_key':'789','t.abst':'Purpose','t.total_amt':'10.00'},sections:[{funcno:'1816',complete:true,rows:history()}],requests:[]}),config};
 vm.createContext(context);vm.runInContext(source,context);
 try{config.prepared=await vm.runInContext('reimbursementApplicantInspect(config)',context);}catch(error){return{error,sent};}
 const result=await vm.runInContext(op==='reject'?'reimbursementApplicantReject(config)':'reimbursementApplicantAgree(config)',context);
 const readback=state.node!=='508'?await vm.runInContext('reimbursementApplicantInspect({...config,readback:true})',context):null;
 return{result,sent,requests,readback};
}
(async()=>{
 const ok=await run();assert.equal(ok.result.approval_dispatched,true);assert.equal(ok.sent.length,1);assert(ok.sent[0].cmd.includes('wfAct:"APPROVAL"'));assert(ok.sent[0].cmd.includes('wfNodeId:"508"'));assert(ok.sent[0].cmd.includes('wfKeyVal:"123"'));assert(!ok.sent[0].cmd.includes('APPLY'));
 for(const mode of ['definition_drift','other_owner','signature','amount','collaborator','sms','unauthorized','check_reject','seal','collab_reject']){const r=await run(mode);assert.equal(r.sent.length,0,mode);}
 const unknown=await run('unknown');assert.equal(unknown.sent.length,1);assert.equal(unknown.result.state,'unknown_original_recovery_required');assert.equal(unknown.result.approval_dispatched,true);
 const stale=await run('stale_list');assert.equal(stale.result.ok,true);assert.equal(stale.readback.completed,true);assert.equal(stale.readback.original.workflow_node_id,'510');assert.equal(stale.readback.original.main_list_node_stale,true);assert.equal(stale.sent.length,1);
 const docs=await run('document_not_ready');assert.equal(docs.result.ok,true);assert.equal(docs.result.documents.documents.length,4);assert(docs.result.documents.documents.every(d=>d.status==='not_ready'));assert.equal(docs.readback.completed,true);
 const returned=await run('returned_original');assert.equal(returned.sent.length,1);assert.equal(returned.result.ok,true);assert.equal(returned.readback.completed,true);assert.equal(returned.readback.original.workflow_cycle.start_date,'2026-11-06 12:00:00');assert.equal(returned.readback.original.history.filter(r=>r['t.node_id']==='508').length,2);assert.equal(returned.readback.original.workflow_cycle.rows.filter(r=>r['t.node_id']==='508').length,1);assert.equal(returned.result.documents.documents.length,4);
 for(const mode of ['missing_cycle_start','other_cycle_owner','ambiguous_cycle_start','unordered_history','duplicate_current_applicant']){const r=await run(mode);assert(r.error,mode);assert.equal(r.sent.length,0,mode);}
 assert(!/\.click\s*\(|\.trigger\s*\(|openExternal|activation_(?:updateUser|huoQuCode)/.test(source));
 // 申请人508节点拒绝退回：单次wfState:reject、尊重短信门禁和NORMAL模式、独立回读-3/578
 const rej=await run('ok','reject');assert.equal(rej.result.ok,true);assert.equal(rej.result.approval_dispatched,true);assert.equal(rej.sent.length,1);assert(rej.sent[0].cmd.includes('wfState:"reject"'));assert(rej.sent[0].cmd.includes('wfComment:"退回修改附件与证明人"'));assert.equal(rej.readback.rejected,true);assert.equal(rej.readback.original.workflow_node_id,'578');
 for(const mode of ['sms','unauthorized','bad_reason','sd_mode','reject_guard_drift','reject_button_drift','other_owner','amount']){const r=await run(mode,'reject');assert.equal(r.sent.length,0,'reject:'+mode);}
 const rejUnknown=await run('unknown','reject');assert.equal(rejUnknown.sent.length,1);assert.equal(rejUnknown.result.state,'unknown_original_recovery_required');assert.equal(rejUnknown.result.approval_dispatched,true);
 console.log('Applicant HTTP: fixed original 508 agree & reject, scope/signature/SMS/native guards, no replay on unknown passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
