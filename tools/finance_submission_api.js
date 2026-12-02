/* 提交选项取学校HTTP确认正文；只修改明确的合同/打印选择，流程节点另行处理。 */
async function reimbursementCheckPrintTemplates(http, contract, error){
  return ReimbursementPageContract.checkPrintTemplates(http,contract,error);
}

function reimbursementSupplementaryInventory(doc){
  const rows=[];
  for(const cell of doc.querySelectorAll('[onclick]')){
    const call=cell.getAttribute('onclick')||'',m=call.match(/^pageOpen_v1\('特殊事项','([^']{1,200})'\)$/);
    if(!m)continue;
    const tr=cell.closest('tr'),cells=[...tr?.cells||[]].map(x=>x.textContent.trim());
    // 学校按单据内容弹出的特殊事项（如InvTitleError发票抬头不匹配、InvBuyCodeError税号不匹配、invApplyTimeRange过期发票）
    // 与总体说明33&33同形：两段相同的字母数字标识。needs_note表示学校提示仍需填写。
    const parts=m[1].split('&'),plain=parts.length===2&&(/^\d+$/.test(parts[0])&&/^[^&\r\n]+$/.test(parts[1])||/^[A-Za-z][A-Za-z0-9_]{1,60}$/.test(parts[0])&&parts[0]===parts[1]);
    if(cells.length!==4||!plain||cells[0]!==parts[0]){rows.push({xtype:m[1],cells,read_only_unparsed:true,needs_note:cells.length===4&&/^请/.test(cells[3])});continue;}
    rows.push({xtype:m[1],spec_type:cells[0],caption:cells[1],response:cells[2],hint:cells[3],needs_note:/^请/.test(cells[3])});
  }
  if(new Set(rows.map(r=>r.xtype)).size!==rows.length)throw Error('SUBMISSION_API_SUPPLEMENTARY_DUPLICATE');
  return rows;
}
function reimbursementSubmissionInventory(doc,serial,mode='daily',observeBoundContract=false){
  const tight=doc.body.textContent.replace(/\s+/g,'');
  const ids=[...tight.matchAll(/报销单号[:：](\d+)/g)].map(m=>m[1]);
  const sections=mode==='remuneration'?tight.includes('中国科学技术大学薪酬业务单'):mode==='daily'&&tight.includes('基本信息')&&tight.includes('报销项信息')&&tight.includes('支付信息');
  if(ids.length!==1||ids[0]!==serial||!sections||!tight.includes('财务审批意见')||!tight.includes('会计审核'))throw Error('SUBMISSION_API_DOCUMENT_INCOMPLETE');
  const controls=[...doc.querySelectorAll('input[name="form_grantcwprint"],input[name^="form_proof_choose"]')];
  const groups=new Map();
  for(const input of controls){
    const name=input.getAttribute('name'),value=input.getAttribute('value');
    if(input.getAttribute('type')!=='radio'||!['Y','N'].includes(value)||input.disabled)throw Error('SUBMISSION_API_RADIO_CONTRACT');
    if(!groups.has(name))groups.set(name,[]);groups.get(name).push(input);
  }
  const original={print:null,proofs:[]};
  for(const [name,inputs]of groups){
    if(inputs.length!==2||new Set(inputs.map(i=>i.getAttribute('value'))).size!==2||inputs.filter(i=>i.checked).length!==1)throw Error('SUBMISSION_API_RADIO_GROUP');
    const selected=inputs.find(i=>i.checked).getAttribute('value'),container=inputs[0].closest('ul');
    if(!container||inputs.some(i=>i.closest('ul')!==container))throw Error('SUBMISSION_API_RADIO_OWNER');
    if(name==='form_grantcwprint'){
      if(container.getAttribute('onclick')!=="pageOpen('委托财务处打印')")throw Error('SUBMISSION_API_PRINT_HANDLER_CHANGED');
      original.print=selected;
    }else{
      const row=inputs[0].closest('tr'),cells=[...row?.cells||[]].map(c=>c.textContent.trim());
      const handler=container.getAttribute('onchange'),match=/^pageOpen_v1\('辅助证据必选','([^']+)'\)$/.exec(handler||'');
      const args=match?.[1].split('&');
      if(!/^form_proof_choose_\d+$/.test(name)||!args||args.length!==3||name!=='form_proof_choose_'+args[0]||cells.length!==4||!cells[0]||!cells[1]||!args[1]||!args[2])throw Error('SUBMISSION_API_PROOF_ROW_CHANGED');
      const contract=/^合同号(?:\[|$)/.test(cells[0]);
      if(contract&&(args[1]!=='合同号'||args[2]!=='合同号'||!(observeBoundContract?/^共\s*\d+\s*笔$/:/^共\s*0\s*笔$/).test(cells[1])))throw Error('SUBMISSION_API_EXISTING_CONTRACT');
      original.proofs.push({name,cells:cells.slice(0,3),ord:args[0],type:args[1],guid:args[2],selected,contract});
    }
  }
  original.proofs.sort((a,b)=>a.name.localeCompare(b.name));
  if(original.print===null)throw Error('SUBMISSION_API_PRINT_GROUP_MISSING');
  if(!original.proofs.some(p=>p.contract)&&tight.includes('合同号'))throw Error('SUBMISSION_API_CONTRACT_SCOPE_UNKNOWN');
  return original;
}

function reimbursementFixedAssetProof(proofs) {
  const rows=proofs.filter(row=>row.type==='物资不入固定资产表' || /^物资不入固定资产申请表(?:\[|$)/.test(row.cells[0]));
  const [row]=rows;
  if(rows.length!==1 || row.type!=='物资不入固定资产表' ||
     !/^物资不入固定资产申请表(?:\[|$)/.test(row.cells[0]) ||
     !/^物资不入固定资产表\/\/\/[0-9]+(?:\.[0-9]{2})?\/$/.test(row.guid) ||
     !/^共\s*0\s*笔$/.test(row.cells[1]) ||
     !['','*错误*尚未绑定物资不入固定资产申请表'].includes(row.cells[2]))
    throw Error('SUBMISSION_API_FIXED_ASSET_PROOF_SCOPE');
  return row;
}

function reimbursementSameOptions(a,b){
  const canonical=ReimbursementNativeForm.canonical;
  return JSON.stringify(canonical(a))===JSON.stringify(canonical(b));
}

function reimbursementProfileOptionChanges(original,options){
  const assetRows=original.proofs.filter(p=>p.type==='物资不入固定资产表'||/^物资不入固定资产申请表(?:\[|$)/.test(p.cells[0]));
  // 本阶段只处理已核验的资产行。发生不明资产行时保留原值并停在派发前。
  if(options.fixed_asset_form_exists?.value===false &&
     original.proofs.some(p=>/固定资产|资产登记/.test(p.cells[0])&&!assetRows.includes(p)))
    throw Error('SUBMISSION_API_ASSET_PROOF_UNSUPPORTED');
  const fixed=options.fixed_asset_form_exists?.value===false&&assetRows.length
    ?reimbursementFixedAssetProof(original.proofs):null;
  const changes=[];
  for(const p of original.proofs)
    if((p.contract&&options.contract_exists?.value===false||p===fixed)&&p.selected!=='N')
      changes.push({kind:'proof',ord:p.ord,type:p.type,guid:p.guid,value:'N'});
  const print=options.delegate_finance_print;
  const target=print?(print.value?'Y':'N'):original.print;
  if(original.print!==target)changes.push({kind:'print',value:target});
  return changes;
}

function reimbursementOptionTarget(original,changes){
  const target={print:original.print,proofs:original.proofs.map(p=>({...p,cells:[...p.cells]}))};
  for(const change of changes){
    if(change.kind==='print'){target.print=change.value;continue;}
    const row=target.proofs.find(p=>p.ord===change.ord&&p.type===change.type&&p.guid===change.guid);
    row.selected=change.value;row.cells[2]='';
  }
  return target;
}

function reimbursementOptionsBasicInput(c,row){
  const basic=c.options_basic;
  if(!basic.apply_acceptor){
    return {...c,basic:{...basic,teacher_id:row.LC_ACCEPTER,teacher_name:row.LC_ACCEPTER_NAME},
      contracts:c.basic_contracts};
  }
  return {...c,basic,contracts:c.basic_contracts};
}

async function reimbursementSubmissionPrepare(c){
  const requests=[],h=createReimbursementHttp(c.expected_userid,{prefix:'SUBMISSION_API',requests,timeout:15000,allowed:['definition','detailsTemplate','printDocument']});
  const hash=ReimbursementPageContract.sha256;
  const profile=c.effective_options, ownerRequired=profile?['contract_exists','fixed_asset_form_exists'].filter(k=>profile[k]?.value===true):[];
  if(!profile&&(c.plan.contract_exists!==false||typeof c.plan.delegate_finance_print!=='boolean'||c.action!=='inspect'&&c.plan.submit_authorized!==true&&!(c.action==='options'&&c.plan.draft_options_authorized===true)))throw Error('SUBMISSION_API_PLAN_SCOPE');
  const read=await reimbursementBusinessApi({...c,action:'bill-read',domain:'basic',contracts:c.basic_contracts});
  if(read.bill['t.status']!=='-99'||read.bill['t.lc_finish']!=='F')throw Error('SUBMISSION_API_NOT_DRAFT');
  const forms=read.sections.filter(s=>s.funcno==='60'&&s.kind==='form'&&s.rows.length===1);
  if(forms.length!==1||forms[0].rows[0].ABST!==c.plan.summary||![forms[0].rows[0].REQ_MOBILE,forms[0].rows[0].REQ_TELE].includes(c.plan.phone))throw Error('SUBMISSION_API_BASIC_MISMATCH');
  const d=await h.post('loadDefinition.action?type=W',{winno:'41',projid:'WF_YBX'}),contract=c.submission_contract;
  const projected=Object.fromEntries(['wins','funcs','funcMap','actMap'].map(k=>[k,d[k]]));
  if(await hash(JSON.stringify(ReimbursementNativeForm.canonical(projected)))!==contract.definition_sha256)throw Error('SUBMISSION_API_DEFINITION_CHANGED');
  await reimbursementCheckPrintTemplates(h,contract,'SUBMISSION_API_NATIVE_HANDLERS_CHANGED');
  const html=await h.post('ybxPrint_yb4PrintHtml.action',{printModel:'P',printType:'报销确认',serialno:c.serial,
    byear:'',dbserver:'',bxId:'',appName:'YBX',bxOrderid:'',sign:'',jsonData:encodeURI('YB!P!NEW!P!'+c.serial+'!P!报销确认!P!'+c.expected_userid+'!P!undefined')},'text');
  const doc=new DOMParser().parseFromString(html,'text/html'),original=reimbursementSubmissionInventory(doc,c.serial,c.system_mode||'daily',ownerRequired.length>0);
  if(c.system_mode==='remuneration'){
    if(original.proofs.length)throw Error('SUBMISSION_API_PAYROLL_UNEXPECTED_PROOFS');
    const salary=await reimbursementRemunerationInspect(c);reimbursementRemunerationPreview(doc,salary,c);
    const payments=await reimbursementBusinessApi({...c,action:'bill-read',domain:'payments',contracts:c.payment_contracts});reimbursementRemunerationNoExtraPayments(payments);
    requests.push(...salary.requests,...payments.requests);
  }
  if(profile){
    let changes=[], basicOptions=null;
    if(!ownerRequired.length){
      changes=reimbursementProfileOptionChanges(original,profile);
      if(c.options_basic){
        const input=reimbursementOptionsBasicInput(c,forms[0].rows[0]);
        const basic=await reimbursementBasicPrepare(input);
        const allowed=new Set(Object.keys(input.basic.fields).map(k=>k.replace('t-','t.')));
        if(input.basic.apply_acceptor){allowed.add('t.lc_accepter');allowed.add('t.lc_accepter_name');}
        if(Object.keys(basic.changes).some(k=>!allowed.has(k)))throw Error('SUBMISSION_API_OPTION_UNDECLARED_BASIC_FIELD');
        basicOptions=Object.fromEntries(['definition_sha256','original','changes','teacher'].map(k=>[k,basic[k]]));
        requests.push(...basic.requests);
      }
    }
    return {ok:true,action:'submission-options-prepare',complete:true,case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,
      business_transport:'native_http',bill:read.bill,original,target:reimbursementOptionTarget(original,changes),changes,
      basic_options:basicOptions,effective_options:profile,requires_owner_confirmation:ownerRequired,
      ...(ownerRequired.length?{message:'需要owner确认并补材料'}:{}),definition_sha256:contract.definition_sha256,
      document_sha256:await hash(html),supplementary_notes:reimbursementSupplementaryInventory(doc),
      native_error_present:doc.body.textContent.includes('*错误*'),system_write:false,save_dispatched:false,
      page_context_modified:false,requests:[...read.requests,...requests]};
  }
  let fixedAsset=null;
  const print=c.plan.delegate_finance_print?'Y':'N';
  if(Object.hasOwn(c.plan,'fixed_asset_form_exists')){
    if(c.plan.fixed_asset_form_exists!==false || c.plan.draft_options_authorized!==true ||
       c.plan.submit_authorized!==false || original.print!==print)throw Error('SUBMISSION_API_FIXED_ASSET_PLAN_SCOPE');
    fixedAsset=reimbursementFixedAssetProof(original.proofs);
  }
  const shouldClear=proof=>proof.contract || proof===fixedAsset;
  const target={print,proofs:original.proofs.map(p=>({...p,cells:shouldClear(p)?[p.cells[0],p.cells[1],'']:[...p.cells],selected:shouldClear(p)?'N':p.selected}))};
  const changes=[];
  for(const p of original.proofs)if(shouldClear(p)&&p.selected!=='N')changes.push({kind:'proof',ord:p.ord,type:p.type,guid:p.guid,value:'N'});
  if(original.print!==target.print)changes.push({kind:'print',value:target.print});
  return {ok:true,action:'submission-options-prepare',complete:true,case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,
    business_transport:'native_http',bill:read.bill,original,target,changes,definition_sha256:contract.definition_sha256,
    document_sha256:await hash(html),supplementary_notes:reimbursementSupplementaryInventory(doc),notes_pending:reimbursementSupplementaryInventory(doc).filter(n=>n.needs_note).map(n=>({xtype:n.xtype,caption:n.caption??n.cells?.[1]??''})),native_error_present:doc.body.textContent.includes('*错误*'),
    system_write:false,save_dispatched:false,page_context_modified:false,requests:[...read.requests,...requests]};
}

async function reimbursementSubmissionOptions(c){
  let dispatched=false,prepared=null,basicSave=null;const requests=[],steps=[];
  try{
    if(c.execute!==true||!c.pending_registered||!c.expected_plan)throw Error('SUBMISSION_API_PENDING_REQUIRED');
    const profile=c.effective_options;
    if(!profile&&c.plan?.submit_authorized!==true&&!(c.action==='options'&&c.plan?.draft_options_authorized===true))throw Error('SUBMISSION_API_PLAN_SCOPE');
    prepared=await reimbursementSubmissionPrepare(c);
    if(prepared.requires_owner_confirmation?.length)throw Error('SUBMISSION_API_OWNER_CONFIRMATION_REQUIRED');
    const keys=['original','target','changes','definition_sha256',...(profile?['basic_options','effective_options']:[])];
    for(const key of keys)
      if(!reimbursementSameOptions(prepared[key],c.expected_plan[key]))throw Error('SUBMISSION_API_PLAN_DRIFT');
    const readbacks=[];
    const checkSaved=async(expected,basicExpected)=>{
      const observed=await reimbursementSubmissionPrepare(c);
      if(observed.requires_owner_confirmation.length||!reimbursementSameOptions(observed.original,expected)||
         !reimbursementSameOptions(observed.basic_options?.original,basicExpected))
        throw Error('SUBMISSION_API_OPTION_INDEPENDENT_READBACK_MISMATCH');
      readbacks.push({document_sha256:observed.document_sha256,options:observed.original,basic:observed.basic_options?.original});
    };
    let basicExpected=prepared.basic_options?.original;
    if(Object.keys(prepared.basic_options?.changes||{}).length){
      const input={...c,basic:{...c.options_basic,teacher_id:prepared.basic_options.teacher.id,
        teacher_name:prepared.basic_options.teacher.name},contracts:c.basic_contracts};
      basicSave=await reimbursementBasicSave({...input,expected_plan:prepared.basic_options});
      dispatched=basicSave.save_dispatched;
      if(basicSave.ok!==true||dispatched!==true)throw Error('SUBMISSION_API_BASIC_OPTION_SAVE_UNCONFIRMED');
      basicExpected={...basicExpected,...prepared.basic_options.changes};
      await checkSaved(prepared.original,basicExpected);
    }
    const h=createReimbursementHttp(c.expected_userid,{prefix:'SUBMISSION_API',requests,timeout:15000,allowed:['procedure']});
    const {data:context,set}=h.contextCopy();set('61-serialno',c.serial);
    set('0-currWin','41');set('0-currFunc','56');set('0-first_hideotherproj','Y');
    for(const change of prepared.changes){
      let button;
      if(change.kind==='print'){
        button=c.submission_contract.buttons['委托财务处打印'];set('61-bx_btinfo_params',change.value);
      }else{
        button=c.submission_contract.buttons['辅助证据必选'];
        set('61-proof_type',change.type);set('61-proof_is_choose','N');set('61-proof_guid',change.guid);
      }
      set('0-currBtn',button.caption);
      let proc;
      if(change.kind==='print'){
        proc=button.procs?.[0];
        if(button.check_func!==''||button.procs.length!==1||proc!=='`$d0f8514dfc28e2bb559cbc2d682cae83:#61-serialno#;#61-bx_btinfo_params#;#0-userinfo.userid#')throw Error('SUBMISSION_API_PRINT_PROCEDURE_CHANGED');
      }else{
        proc=button.procs?.[0];
        if(button.check_func!==''||button.procs.length!==1||proc!=='`$b0383288f33b830fdf11b0cf22dec952:#61-serialno#;#61-proof_type#;#61-proof_is_choose#;#61-proof_guid#;#0-userinfo.username#;#0-userinfo.userid#')throw Error('SUBMISSION_API_PROOF_PROCEDURE_CHANGED');
      }
      steps.push({...change,state:'dispatched'});dispatched=true;
      const raw=await h.post('common_callProc.action',{procName:proc.split(':')[0].slice(1),userData:JSON.stringify(context),projid:'WF_YBX'},'text');
      steps.at(-1).native_response=raw;
      const keys=[...raw.matchAll(/(?:local\(|;)([^():;]+):/g)].map(m=>m[1]);
      if(keys.some(k=>!(/^(?:61-(?!serialno$|node_id$|wf_name$)[A-Za-z0-9_.]+|0-jump_flag)$/i.test(k))))throw Error('SUBMISSION_API_OPTION_CONTEXT');
      // Auxiliary refresh hints are retained, never applied to UC or executed.
      if(!ReimbursementNativeProtocol.response(raw,keys).accepted)throw Error('SUBMISSION_API_OPTION_REJECTED');
      steps.at(-1).state='accepted';
      if(profile)await checkSaved(reimbursementOptionTarget(prepared.original,steps),basicExpected);
    }
    return {...prepared,action:'submission-options-save',state:dispatched?'saved_independent_readback_required':'already_matches_readback_required',
      system_write:dispatched,save_dispatched:dispatched,steps,...(profile?{basic_save:basicSave,step_readbacks:readbacks}:{}),requests:[...prepared.requests,...requests],requires_readback:true,workflow_started_by_action:false,finalApproval:false};
  }catch(error){return {ok:false,action:'submission-options-save',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,
    business_transport:'native_http',system_write:dispatched,save_dispatched:dispatched,prepared,steps,...(c.effective_options?{basic_save:basicSave}:{}),requests,
    state:dispatched?'unknown_save_readback_required':'rejected_before_save',error:String(error.message),requires_readback:true,finalApproval:false};}
}
