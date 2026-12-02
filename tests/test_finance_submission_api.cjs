const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),{webcrypto,createHash}=require('node:crypto');
const source=['finance_account.js','finance_page_contract.js','finance_http.js','finance_native_protocol.js','finance_native_form.js','finance_submission_api.js'].map(n=>fs.readFileSync(__dirname+'/../tools/'+n,'utf8')).join('\n');
const canonical=v=>Array.isArray(v)?v.map(canonical):v&&typeof v==='object'?Object.fromEntries(Object.keys(v).sort().map(k=>[k,canonical(v[k])])):v;
const hash=v=>createHash('sha256').update(v).digest('hex');
function doc(mode='ok',selectedValues={}){
  const inputs=[];
  function group(name,selected,handler,cells){
    const container={getAttribute:k=>k===(name==='form_grantcwprint'?'onclick':'onchange')?handler:null};
    const row={cells:cells?.map(textContent=>({textContent}))};
    for(const value of ['Y','N'])inputs.push({checked:value===(selectedValues[name]??selected),disabled:mode==='disabled',
      getAttribute:k=>({name,value,type:'radio'}[k]??null),closest:k=>k==='ul'?container:row});
  }
  group('form_grantcwprint',['noop','delegate','asset_profile','asset_profile_stale','asset_owner'].includes(mode)?'N':'Y',"pageOpen('委托财务处打印')");
  group('form_proof_choose_1',mode==='noop'?'N':'Y',"pageOpen_v1('辅助证据必选','1&合同号&合同号')",['合同号[报销项：材料费]',mode==='contract_present'?'共1笔':'共0笔',selectedValues.form_proof_choose_1==='N'?'':'原生合同说明','是否选择']);
  group('form_proof_choose_2','Y',"pageOpen_v1('辅助证据必选','2&材料申请&original-guid')",['材料申请','共1笔','原生材料说明','是否选择']);
  if(mode.startsWith('asset'))group('form_proof_choose_3','Y',
    "pageOpen_v1('辅助证据必选','3&物资不入固定资产表&物资不入固定资产表///3.50/')",
    ['物资不入固定资产申请表[报销项：材料费]',mode==='asset_bound'?'共1笔':'共0笔',selectedValues.form_proof_choose_3==='N'?'':'*错误*尚未绑定物资不入固定资产申请表','是否选择']);
  if(mode==='duplicate')inputs.push(inputs[0]);
  return {body:{textContent:(mode==='identity'?'报销单号：999':'报销单号：123')+' 基本信息 报销项信息 支付信息 财务审批意见 会计审核'},querySelectorAll:()=>inputs};
}
const innerTemplate = account => '    <div id="sys_abc" style="display: none">\n      '+account+'\n    </div>\n<script>original()</script>';
const normalizedTemplate = innerTemplate('{{YBX_ACCOUNT}}');

async function fixture(mode='ok'){
  const current={};
  const print={caption:'委托财务处打印',check_func:'',procs:['`$d0f8514dfc28e2bb559cbc2d682cae83:#61-serialno#;#61-bx_btinfo_params#;#0-userinfo.userid#']};
  const proof={caption:'辅助证据必选',check_func:'',procs:['`$b0383288f33b830fdf11b0cf22dec952:#61-serialno#;#61-proof_type#;#61-proof_is_choose#;#61-proof_guid#;#0-userinfo.username#;#0-userinfo.userid#']};
  const definition={wins:[{winno:'41',beforeLoadProcs:['`$f4d49885b898048c118d6c420973cc8b:#0-userinfo.userid#;#61-serialno#']}],funcs:[],funcMap:{},actMap:{}},shell='fixed shell',inner=innerTemplate(mode==='alternate_account'?'STUDENT02':'TEST001'),sent=[];
  const writes=()=>sent.filter(o=>o.url==='common_callProc.action'||o.url==='commonUpdate_responseButtonEvent.action'&&!o.data.cmd.includes('f4d49885b898048c118d6c420973cc8b'));
  const uc={'0-USERINFO.USERID':'TEST001','0-USERINFO.USERNAME':'Synthetic Operator','WF_YBX$61-SERIALNO':'OTHER'},before=JSON.stringify(uc);
  const $={getProjID:()=> 'WF_YBX',UC:{userData:uc,bindData:()=> 'TEST001'},ajax:o=>({done(fn){this.fn=fn;return this;},fail(fn){
    sent.push(o);let result;
    if(o.url.startsWith('loadDefinition'))result=definition;
    else if(o.url==='redirectCustomPage.action')result=o.data.url.endsWith('bx_dtl.jsp')?(mode==='handler'?inner.replace('original','Original'):inner):shell;
    else if(o.url==='ybxPrint_yb4PrintHtml.action')result='synthetic confirmation HTML';
    else{
      assert(['commonUpdate_responseButtonEvent.action','common_callProc.action'].includes(o.url));const ctx=JSON.parse(o.data.userContext||o.data.userData);assert.equal(ctx['WF_YBX$61-SERIALNO'],'123');
      const initialization=o.data.cmd?.includes('f4d49885b898048c118d6c420973cc8b');
      if(!initialization&&o.data.procName==='$b0383288f33b830fdf11b0cf22dec952'){
        const fixedAsset=['asset','asset_profile','asset_profile_stale'].includes(mode)&&writes().length===2;
        assert.equal(ctx['WF_YBX$61-PROOF_TYPE'],fixedAsset?'物资不入固定资产表':'合同号');
        assert.equal(ctx['WF_YBX$61-PROOF_IS_CHOOSE'],'N');
        assert.equal(ctx['WF_YBX$61-PROOF_GUID'],fixedAsset?'物资不入固定资产表///3.50/':'合同号');
        if(mode==='asset_profile'||mode==='asset_profile_stale'&&!fixedAsset)
          current[fixedAsset?'form_proof_choose_3':'form_proof_choose_1']='N';
      }
      else if(!initialization){assert.equal(o.data.procName,'$d0f8514dfc28e2bb559cbc2d682cae83');assert.equal(ctx['WF_YBX$61-BX_BTINFO_PARAMS'],['delegate','asset_profile'].includes(mode)?'Y':'N');if(mode==='asset_profile')current.form_grantcwprint='Y';}
      if(mode==='unknown'&&!initialization){fn({status:0},'timeout');return this;}result=mode==='judge'&&!initialization?'judge:学校提示':'pass';
    }
    this.fn(result);return this;}})};
  const ctx=vm.createContext({performance,crypto:webcrypto,TextEncoder,window:{jQuery:$},location:{origin:'https://cwzh.ustc.edu.cn',pathname:'/YBX/main.jsp'},DOMParser:class{parseFromString(){return doc(mode,current);}},
    reimbursementBusinessApi:async()=>({bill:{'t.status':'-99','t.lc_finish':'F'},requests:[],sections:[{funcno:'60',kind:'form',rows:[{ABST:'Synthetic purpose',REQ_MOBILE:'13000000000'}]}]})});
  vm.runInContext(source+';this.prepare=reimbursementSubmissionPrepare;this.save=reimbursementSubmissionOptions;',ctx);
  const c={case_id:'fixture',serial:'123',expected_userid:'TEST001',expected_amount:'1.00',plan:{summary:'Synthetic purpose',phone:'13000000000',contract_exists:false,delegate_finance_print:false,submit_authorized:true},
    basic_contracts:[],submission_contract:{definition_sha256:hash(JSON.stringify(canonical(definition))),shell_sha256:hash(shell),inner_normalization:'sys_abc_account_v1',inner_sha256:hash(normalizedTemplate),buttons:{'委托财务处打印':print,'辅助证据必选':proof}}};
  try{
    if(mode==='delegate')c.plan.delegate_finance_print=true;
    if(mode==='options_only'){c.action='options';c.plan.submit_authorized=false;c.plan.draft_options_authorized=true;}
    if(mode.startsWith('asset')){
      c.action='options';
      Object.assign(c.plan,{submit_authorized:false,draft_options_authorized:true,
                           fixed_asset_form_exists:false,delegate_finance_print:mode!=='asset_print_change'});
    }
    if(['asset_profile','asset_profile_stale','asset_owner','profile_noop'].includes(mode)){
      const options={contract_exists:{value:false,source:'D0007'},fixed_asset_form_exists:{value:mode==='asset_owner',source:'合成'},
        delegate_finance_print:{value:true,source:'D0010'}};
      if(mode==='profile_noop')current.form_proof_choose_1='N';
      Object.assign(c,{action:'options',effective_options:options});
      const p=await ctx.prepare(c);
      assert.equal(writes().length,0);
      const result=await ctx.save({...c,execute:true,pending_registered:true,expected_plan:p});
      if(mode==='asset_profile'){
        assert.equal(writes().length,3);
        assert.equal(result.step_readbacks.length,3);
        assert.equal(result.step_readbacks[1].options.proofs[2].selected,'N');
        assert.equal(result.step_readbacks[2].options.print,'Y');
        assert.equal(result.step_readbacks[2].options.proofs[1].selected,'Y');
      }else if(mode==='asset_profile_stale'){
        assert.equal(writes().length,2);
        assert.equal(result.error,'SUBMISSION_API_OPTION_INDEPENDENT_READBACK_MISMATCH');
      }else{
        assert.equal(writes().length,0);
        assert.equal(p.changes.length,0);
        if(mode==='asset_owner')assert.deepEqual([...p.requires_owner_confirmation],['fixed_asset_form_exists']);
      }
      return result;
    }
    if(mode==='readonly'){
      c.action='inspect';c.plan.submit_authorized=false;
      const p=await ctx.prepare(c);assert.equal(p.system_write,false);
      const denied=await ctx.save({...c,execute:true,pending_registered:true,expected_plan:p});
      assert.equal(denied.state,'rejected_before_save');assert.equal(denied.error,'SUBMISSION_API_PLAN_SCOPE');
      assert.equal(writes().length,0);return denied;
    }
    const p=await ctx.prepare(c);assert.equal(writes().length,0);assert.equal(p.target.proofs[1].selected,'Y');
    if(mode==='asset'){
      assert.equal(p.target.print,'Y');
      assert.equal(p.target.proofs[2].selected,'N');
      assert.equal(p.target.proofs[2].cells[2],'');
    }
    if(mode==='drift')p.original.proofs[1].selected='N';
    const result=await ctx.save({...c,execute:true,pending_registered:mode!=='pending',expected_plan:p});
    const count=writes().length;
    assert.equal(count,['drift','pending','noop'].includes(mode)?0:['unknown','judge'].includes(mode)?1:2);return result;
  }finally{assert.equal(JSON.stringify(uc),before);}
}
(async()=>{
  const hashContext=vm.createContext({crypto:webcrypto,TextEncoder});vm.runInContext(source,hashContext);
  const verify=async (inner,shell='shell')=>hashContext.reimbursementCheckPrintTemplates(
    {post:async (_endpoint,{url})=>url.endsWith('bx_dtl.jsp')?inner:shell},
    {inner_normalization:'sys_abc_account_v1',shell_sha256:hash('shell'),inner_sha256:hash(normalizedTemplate)},'TEMPLATE_CHANGED');
  await verify(innerTemplate('TEST001'));
  await verify(innerTemplate('STAFF02'));
  await assert.rejects(verify(innerTemplate('TEST001').replace('original','Original')),/TEMPLATE_CHANGED/);
  await assert.rejects(verify(innerTemplate('TEST001').replace('      TEST','     TEST')),/TEMPLATE_CHANGED/);
  await assert.rejects(verify(innerTemplate('TEST001')+'\n'+innerTemplate('STAFF02')),/TEMPLATE_CHANGED/);
  await assert.rejects(verify(innerTemplate('TEST001'),'Shell'),/TEMPLATE_CHANGED/);
  const inventoryContext=vm.createContext({});vm.runInContext(source,inventoryContext);
  const cell=(xtype,cells)=>({getAttribute:()=>"pageOpen_v1('特殊事项','"+xtype+"')",closest:()=>({cells:cells.map(textContent=>({textContent}))})});
  const rows=[cell('33&33',['33','其他附件','','可填写']),cell('维修费&维修费',['维修费','维修明细','','请填写并上传'])];
  const notes=inventoryContext.reimbursementSupplementaryInventory({querySelectorAll:()=>rows});
  assert.equal(notes.length,2);assert.equal(notes[1].xtype,'维修费&维修费');assert.equal(notes[0].needs_note,false);assert.equal(notes[1].needs_note,true);
  const raised=inventoryContext.reimbursementSupplementaryInventory({querySelectorAll:()=>[cell('InvBuyCodeError&InvBuyCodeError',['InvBuyCodeError','发票税号不匹配','相关发票[普/全电票/1]','请填写说明']),cell('33&33',['33','上传其他附件','','已填写']),cell('Foo&Bar',['Foo','x','','请填写说明'])]});
  assert.equal(raised[0].caption,'发票税号不匹配');assert.equal(raised[0].needs_note,true);assert(!raised[0].read_only_unparsed);assert.equal(raised[1].needs_note,false);assert.equal(raised[2].read_only_unparsed,true);assert.equal(raised[2].needs_note,true);
  assert.throws(()=>inventoryContext.reimbursementSupplementaryInventory({querySelectorAll:()=>[rows[0],rows[0]]}));
  await fixture('readonly');
  assert.equal((await fixture('asset')).ok,true);
  await assert.rejects(fixture('asset_bound'),/FIXED_ASSET_PROOF_SCOPE/);
  await assert.rejects(fixture('asset_print_change'),/FIXED_ASSET_PLAN_SCOPE/);
  await fixture('alternate_account');
  assert.equal((await fixture('asset_profile')).state,'saved_independent_readback_required');
  assert.equal((await fixture('asset_profile_stale')).state,'unknown_save_readback_required');
  assert.equal((await fixture('asset_owner')).state,'rejected_before_save');
  assert.equal((await fixture('profile_noop')).save_dispatched,false);
  assert.equal((await fixture('options_only')).state,'saved_independent_readback_required');
  assert.equal((await fixture('delegate')).target.print,'Y');
  assert.equal((await fixture()).state,'saved_independent_readback_required');assert.equal((await fixture('noop')).save_dispatched,false);
  for(const m of ['drift','pending'])assert.equal((await fixture(m)).state,'rejected_before_save');
  for(const m of ['unknown','judge'])assert.equal((await fixture(m)).state,'unknown_save_readback_required');
  for(const m of ['disabled','duplicate','identity','contract_present','handler'])await assert.rejects(()=>fixture(m));
  assert(!/\.click\s*\(|\.trigger\s*\(|dispatchEvent|eval\s*\(/.test(source));
  console.log('native submission options: exact source, complete groups, preserve other proofs, no-op and unknown hold passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
