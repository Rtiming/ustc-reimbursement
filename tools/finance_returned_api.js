/* 本人被拒绝(-3/578)或尚未审批的申请人508节点(-2/508)日常原单修改入口；只回到同号草稿，不建单、不审批。 */
function reimbursementReturnedCurrentCycle(rows, userid) {
  const stamp=/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/;
  if(!Array.isArray(rows)||!rows.length||rows.some((r,i)=>!stamp.test(r['t.op_date']||'')||i>0&&rows[i-1]['t.op_date']<r['t.op_date']))throw Error('RETURNED_API_HISTORY_ORDER_UNKNOWN');
  const starts=rows.map((r,i)=>({r,i})).filter(x=>x.r['t.node_id']==='513'&&x.r['t.node_name']==='预约流程-起点活动');
  const start=starts[0];
  if(!start||start.r['t.operator']!==userid||start.r['t.op_comment']!=='申请人提交申请'||starts.slice(1).some(x=>x.r['t.op_date']>=start.r['t.op_date']))throw Error('RETURNED_API_CURRENT_CYCLE_UNKNOWN');
  const cycleRows=rows.slice(0,start.i+1);
  const applicant=cycleRows.filter(r=>r['t.node_id']==='508'&&r['t.node_name']==='预约流程-申请人');
  const others=cycleRows.filter(r=>!['513','508'].includes(r['t.node_id']));
  if(applicant.length!==1||applicant[0]['t.operator']||!String(applicant[0]['t.appinfo']||'').startsWith(userid+'-')||others.length)throw Error('RETURNED_API_APPLICANT_NODE_NOT_PENDING');
  return {start_date:start.r['t.op_date'],start_index:start.i,rows:cycleRows};
}
function reimbursementReturnedParseLocal(raw) {
  const updates=Object.create(null);
  if(typeof raw!=='string')return updates;
  for(const match of raw.matchAll(/local\(([^()]*)\)/g)){
    for(const segment of match[1].split(';')){
      const idx=segment.indexOf(':');
      if(idx<=0)continue;
      const key=segment.slice(0,idx).trim().toUpperCase(),val=segment.slice(idx+1).trim();
      if(key)updates[key]=val;
    }
  }
  return updates;
}
function reimbursementReturnedIdentity(c, read, draft=false) {
  const b=read.bill;
  const accepted=draft
    ? b['t.status']==='-99'
    : (b['t.status']==='-3'&&b['t.node_id']==='578'||b['t.status']==='-2'&&b['t.node_id']==='508')&&b['t.wf_name']==='YBX_LC'&&/^\d+$/.test(b['t.uni_key']);
  if(!read.ok||!read.complete||read.serial!==c.serial||read.expected_userid!==c.expected_userid||
    b['t.serial_no']!==c.serial||!b['t.REQ_INFO']?.startsWith(c.expected_userid+'-')||
    ReimbursementHttpValues.moneyCents(b['t.total_amt'])!==ReimbursementHttpValues.moneyCents(c.expected_amount)||
    b['t.bx_type']!=='1'||b['t.lc_finish']!=='F'||!accepted)throw Error('RETURNED_API_OWN_REJECTED_DAILY_REQUIRED');
  const sections=read.sections.filter(s=>s.funcno==='533'&&s.complete===true),rows=sections[0]?.rows;
  if(sections.length!==1||!Array.isArray(rows)||JSON.stringify(rows.map(r=>r['t.tk_guid']).sort())!==JSON.stringify([...c.expected_guids].sort()))throw Error('RETURNED_API_INVOICE_SET');
  return {bill:b,rows};
}
async function reimbursementReturnedPrepare(c) {
  const requests=[],http=createReimbursementHttp(c.expected_userid,{prefix:'RETURNED_API',requests,timeout:15000,allowed:['definition']});
  const d=await http.post('loadDefinition.action?type=W',{winno:'70',projid:'WF_YBX'});
  const projection=Object.fromEntries(['wins','funcs','funcMap','actMap'].map(k=>[k,d[k]]));
  const digest=await ReimbursementPageContract.sha256(JSON.stringify(ReimbursementNativeForm.canonical(projection)));
  const w71=d.wins.find(w=>String(w.winno)==='71');
  const buttons=w71?.func_btns.filter(b=>b.btnguid===c.returned_contract.button.btnguid)||[];
  if(digest!==c.returned_contract.definition_sha256||buttons.length!==1||JSON.stringify(ReimbursementNativeForm.canonical(buttons[0]))!==JSON.stringify(ReimbursementNativeForm.canonical(c.returned_contract.button))||buttons[0].caption!=='修改'||buttons[0].wf_enabled)throw Error('RETURNED_API_DEFINITION_CHANGED');
  if(c.returned_contract.close_workflow_button){
    const closeBtns=w71?.func_btns.filter(b=>b.btnguid===c.returned_contract.close_workflow_button.btnguid)||[];
    if(closeBtns.length!==1||JSON.stringify(ReimbursementNativeForm.canonical(closeBtns[0]))!==JSON.stringify(ReimbursementNativeForm.canonical(c.returned_contract.close_workflow_button))||closeBtns[0].caption!=='修改关闭 流程'||closeBtns[0].wf_enabled!==true||closeBtns[0].wf_state!=='close')throw Error('RETURNED_API_CLOSE_WORKFLOW_DEFINITION_CHANGED');
  }
  const read=await reimbursementBusinessApi({...c,action:'bill-read',domain:'used_invoices',contracts:c.used_contracts});
  const original=reimbursementReturnedIdentity(c,read);
  const extraRequests=[...read.requests,...requests];
  let workflowCycle=null;
  if(original.bill['t.status']==='-2'){
    if(!c.returned_contract.close_workflow_button||!Array.isArray(c.submission_contracts)||!c.submission_contracts.length)throw Error('RETURNED_API_CLOSE_WORKFLOW_CONTRACT_REQUIRED');
    const sub=await reimbursementBusinessApi({...c,action:'bill-read',domain:'submission',contracts:c.submission_contracts});
    const history=sub.sections?.find(s=>s.funcno==='1816');
    if(!sub.ok||!sub.complete||history?.complete!==true||sub.bill['t.serial_no']!==c.serial||sub.bill['t.status']!=='-2'||sub.bill['t.node_id']!=='508'||sub.bill['t.uni_key']!==original.bill['t.uni_key']||sub.bill['t.wf_name']!=='YBX_LC')throw Error('RETURNED_API_APPLICANT_HISTORY_MISMATCH');
    workflowCycle=reimbursementReturnedCurrentCycle(history.rows,c.expected_userid);
    extraRequests.push(...(sub.requests||[]));
  }
  return {ok:true,complete:true,action:'returned-prepare',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,...original,
    ...(workflowCycle?{workflow_cycle:workflowCycle}:{}),
    definition_sha256:digest,business_transport:'native_http',system_write:false,save_dispatched:false,requests:extraRequests};
}
async function reimbursementReturnedOpen(c) {
  if(!c.execute||!c.pending_registered||!c.prepared?.ok)throw Error('RETURNED_API_PENDING_REQUIRED');
  if(c.action==='returned-confirm'&&c.confirmation?.native_response!=='judge:如您需要修改，将会使报销单进入草稿状态，需重新提交后进入流程审批')throw Error('RETURNED_API_CONFIRMATION_REQUIRED');
  const fresh=await reimbursementReturnedPrepare(c);
  for(const k of ['bill','rows','definition_sha256','workflow_cycle'])if(JSON.stringify(ReimbursementNativeForm.canonical(fresh[k]??null))!==JSON.stringify(ReimbursementNativeForm.canonical(c.prepared[k]??null)))throw Error('RETURNED_API_SOURCE_CHANGED');
  const requests=[],http=createReimbursementHttp(c.expected_userid,{prefix:'RETURNED_API',requests,timeout:30000,allowed:['button']}),{data:context,set}=http.contextCopy();
  set('61-serialno',c.serial);set('101-t.serial_no',c.serial);set('101-MultiRows',c.serial);set('101-MultiCount','1');
  if(fresh.bill['t.uni_key'])set('101-t.uni_key',fresh.bill['t.uni_key']);
  if(fresh.bill['t.wf_name'])set('101-t.wf_name',fresh.bill['t.wf_name']);
  if(fresh.bill['t.node_id'])set('101-t.node_id',fresh.bill['t.node_id']);
  if(fresh.bill['t.basetable_key'])set('101-t.basetable_key',fresh.bill['t.basetable_key']);
  if(fresh.bill['t.project_id'])set('101-t.project_id',fresh.bill['t.project_id']);
  const registry='__ustcReturnedOriginalV1';if(!window[registry])Object.defineProperty(window,registry,{value:Object.create(null)});
  if(window[registry][c.token])throw Error('RETURNED_API_ORIGINAL_INTENT_ONLY');window[registry][c.token]={case_id:c.case_id,serial:c.serial};
  const r={ok:false,action:'returned-open',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,token:c.token,
    business_transport:'native_http',system_write:true,save_dispatched:true,close_workflow_dispatched:false,requests};
  try {
    const b=c.returned_contract.button;
    r.native_response=await http.post('commonUpdate_responseButtonEvent.action',{cmd:ReimbursementNativeProtocol.command(c.action==='returned-confirm'?'':b.check_func,b.procs,context,{}),projid:'WF_YBX',userContext:JSON.stringify(context),async:false},'text');
    r.ok=/^(pass|success)(?=[:;]|local\(|$)/.test(r.native_response);
    r.state=r.ok?'original_opened_readback_required':'original_result_unconfirmed';
    if(r.ok){
      const updates=reimbursementReturnedParseLocal(r.native_response);
      const rawCount=updates['0-UPDATE_LC_COUNT']||'0';
      if(!/^\d+$/.test(rawCount))throw Error('RETURNED_API_LC_COUNT_INVALID');
      const lcCount=Number(rawCount);
      r.update_lc_count=lcCount;
      // 与原生after_apply_list_update一致：若存在未关闭流程实例，立即调用“修改关闭 流程”关闭原流程实例。
      if(lcCount>0){
        const closeBtn=c.returned_contract.close_workflow_button;
        if(!closeBtn)throw Error('RETURNED_API_CLOSE_WORKFLOW_BUTTON_REQUIRED');
        const uniKey=updates['101-T.UNI_KEY']||fresh.bill['t.uni_key'];
        const nodeId=updates['101-T.NODE_ID']||fresh.bill['t.node_id'];
        const baseKey=updates['101-T.BASETABLE_KEY']||c.serial;
        const serialVal=updates['101-T.SERIAL_NO']||c.serial;
        const wfName=(updates['0-YBX_WF_NAME']||updates['101-T.WF_NAME']||fresh.bill['t.wf_name']||'').trim();
        if(uniKey!==fresh.bill['t.uni_key']||nodeId!==fresh.bill['t.node_id']||baseKey!==c.serial||serialVal!==c.serial||wfName!=='YBX_LC')throw Error('RETURNED_API_CLOSE_WORKFLOW_IDENTITY_MISMATCH');
        for(const[k,v]of Object.entries({'101-t.uni_key':uniKey,'101-t.serial_no':serialVal,'101-wf_inst.PROJECT_ID':updates['101-T.PROJECT_ID']||fresh.bill['t.project_id']||'WF_YBX','101-wf_inst.WF_NAME':wfName,'101-wf_inst.UNI_KEY':uniKey,'101-wf_inst.BASETABLE_KEY':baseKey,'101-wf_inst.NODE_ID':nodeId}))set(k,v);
        const wf={wfName,wfAct:'',wfNodeId:nodeId,wfState:'close',wfUniKey:uniKey,wfVars:':[]',wfKeyVal:baseKey,wfComment:'',wfCollab:'none',wfSecretaryRoleGuid:'',wfPdf:''};
        r.close_workflow_dispatched=true;
        r.close_workflow_response=await http.post('commonUpdate_responseButtonEvent.action',{cmd:ReimbursementNativeProtocol.command(closeBtn.check_func||'',closeBtn.procs,context,{},wf),projid:'WF_YBX',userContext:JSON.stringify(context),async:false},'text');
        r.ok=/^(pass|success)(?=[:;]|local\(|$)/.test(r.close_workflow_response);
        r.state=r.ok?'original_opened_readback_required':'close_workflow_unconfirmed';
      }
    }
  } catch(e) {r.ok=false;r.error=e.message;r.state='original_result_unknown';}
  return r;
}
async function reimbursementReturnedReadback(c) {
  const read=await reimbursementBusinessApi({...c,action:'bill-read',domain:'used_invoices',contracts:c.used_contracts});
  const current=reimbursementReturnedIdentity(c,read,true);
  const sort=rows=>ReimbursementNativeForm.canonical([...rows].sort((a,b)=>a['t.tk_guid'].localeCompare(b['t.tk_guid'])).map(row=>Object.fromEntries(Object.entries(row).filter(([k])=>k!=='t.status_name'))));
  if(JSON.stringify(sort(current.rows))!==JSON.stringify(sort(c.prepared.rows)))throw Error('RETURNED_API_ORIGINAL_INVOICES_CHANGED');
  for(const k of ['t.serial_no','t.abst','t.total_amt','t.REQ_INFO','t.req_mobile','t.uni_prj_code','t.banksname','t.bx_type'])if(current.bill[k]!==c.prepared.bill[k])throw Error('RETURNED_API_FINANCIAL_FIELDS_CHANGED');
  const requests=[...read.requests];
  let pendingApprovalCleared=null;
  if(c.prepared.bill['t.status']==='-2'){
    if(current.bill['t.node_id']||current.bill['t.uni_key'])throw Error('RETURNED_API_WORKFLOW_INSTANCE_STILL_ACTIVE');
    if(!Array.isArray(c.approval_contracts)||!c.approval_contracts.length)throw Error('RETURNED_API_APPROVAL_READBACK_CONTRACT_REQUIRED');
    const approvals=await reimbursementBusinessApi({...c,action:'approvals-list',contracts:c.approval_contracts});
    if(!approvals.ok||!approvals.complete||approvals.rows.some(row=>row['t.serial_no']===c.serial))throw Error('RETURNED_API_APPROVAL_TASK_STILL_ACTIVE');
    pendingApprovalCleared=true;
    requests.push(...(approvals.requests||[]));
  }
  return {ok:true,complete:true,action:'returned-readback',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,
    ...current,...(pendingApprovalCleared!==null?{pending_approval_cleared:pendingApprovalCleared}:{}),
    original_serial_preserved:true,original_invoice_set_preserved:true,business_transport:'native_http',system_write:false,requests};
}
