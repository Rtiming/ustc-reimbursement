const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const {webcrypto,createHash}=require('node:crypto');
const source=['finance_page_contract.js','finance_http.js','finance_native_protocol.js','finance_payments_api.js'].map(n=>fs.readFileSync(__dirname+'/../tools/'+n,'utf8')).join('\n');
const canonical=v=>Array.isArray(v)?v.map(canonical):v&&typeof v==='object'?Object.fromEntries(Object.keys(v).sort().map(k=>[k,canonical(v[k])])):v;
async function run(mode='ok',write=false,validate=false){
  const fields={19:['bx_amt','wt_amt','yt_amt','clr_amt'],22:['sno','sname','depart','cnt1','bankacnt','bankname','key','amount','remark'],24:['banksname','bankacnt','bankname','amount','remark','taxpayer_ord','is_entrust_bj_laboratory']};
  if(mode.endsWith('_internal'))fields[994]=['transfer','zr_proj','amount','proj_name','remark'];
  const definition={wins:[{winno:13,funcno:'19',beforeLoadProcs:['`$'+'f'.repeat(32)+':#61-serialno#;#0-userinfo.userid#'],func_btns:[{btnguid:'SAVE',pre_check:true,check_func:'',
    procs:['`$'+'a'.repeat(32)+':#19-t.bx_amt#;#19-t.yt_amt#;#19-t.wt_amt#;#22-t.sno#;#22-t.bankacnt#;#22-t.key#;#22-t.amount#;#24-t.banksname#;#61-bankcheck_id#;#61-serialno#;#0-userinfo.userid#']} ]},...Object.keys(fields).filter(no=>no!=='19').map(no=>({winno:'child'+no,funcno:no}))],
    funcs:Object.entries(fields).map(([no,names])=>({funcno:no,multiRec:no!=='19',formFields:names.map(n=>({fieldname:'t.'+n,
      binding_data:no==='22'&&n==='sno'?'@$df52e671fa8782a8f989c8f7c934542e|#22-t.sno#,#0-userinfo.userid#,#61-serialno#':''}))})),funcMap:{},actMap:{}};
  if(validate)definition.wins[0].func_btns[0].check_func='`$'+'b'.repeat(32)+':#19-t.yt_amt#;#22-t.amount#;#61-serialno#';
  const hash=createHash('sha256').update(JSON.stringify(canonical(definition))).digest('hex');
  const draftDefinition={wins:[{winno:71,func_btns:[{btnguid:'MODIFY',caption:'修改',check_func:'`$'+'e'.repeat(32)+':#101-t.serial_no#;#101-MultiRows#;#101-MultiCount#;#0-userinfo.userid#',procs:['`$'+'c'.repeat(32)+':#101-t.serial_no#;#0-userinfo.userid#','`$'+'d'.repeat(32)+':#101-MultiRows#;#0-userinfo.userid#']}]}],funcs:[{funcno:101,multifields:'t.serial_no'}],funcMap:{},actMap:{}};
  const draftHash=createHash('sha256').update(JSON.stringify(canonical(draftDefinition))).digest('hex');
  const original={19:[{BX_AMT:'10.00',WT_AMT:'10.00',YT_AMT:'0.00',CLR_AMT:'0.00'}],22:[Object.fromEntries(fields[22].map(n=>[n.toUpperCase(),'']))],24:[Object.fromEntries(fields[24].map(n=>[n.toUpperCase(),'']))]};
  if(fields[994])original[994]=[{TRANSFER:'转其他费用',ZR_PROJ:'',AMOUNT:mode==='active_internal'?'1.00':'0.00',PROJ_NAME:'',REMARK:''}];
  const pay=[{mode:'bank_transfer',person_id:'S001',name:'Student A',amount:'4.00',remark:'备注'},{mode:'bank_transfer',person_id:'S002',name:'Student B',amount:'6.00'}];
  const corporate=mode.startsWith('corporate'),mixed=mode.startsWith('mixed');
  if(mixed){pay.splice(1,1,...['A','B'].map((n,i)=>({mode:'corporate_transfer',name:'Company '+n,bank_name:'Branch '+n,bank_account:'12345678901'+i,amount:'3.00',expected_userid:'TEST001',source_refs:['synthetic-'+n]})));}
  if(mode==='mixed_bad_total')pay[1].amount='2.00';
  if(mode==='mixed_duplicate_account')pay[2].bank_account=pay[1].bank_account;
  if(mode==='mixed_foreign')Object.assign(original[24][0],{BANKSNAME:'Foreign',BANKACNT:'999999999999',AMOUNT:'1.00'});
  if(corporate){pay.splice(0,pay.length,{mode:'corporate_transfer',name:'Synthetic Company',bank_name:'Synthetic Branch',bank_account:'1234 5678 9012',amount:'10.00',expected_userid:'TEST001',source_refs:['synthetic-account-letter'],remark:'用途'});Object.assign(original[24][0],{BANKSNAME:'Synthetic Company',BANKACNT:'1234 5678 9012',BANKNAME:'123456789012/Synthetic Branch',TAXPAYER_ORD:'native-original-id'});}
  const uc={'0-USERINFO.USERID':'TEST001','0-USERINFO.USERNAME':'Operator','0-G0SERIALNO':'OTHER','0-CARDCHECK_BXDLR':['no_check','validate_unknown'].includes(mode)?'F':'T','WF_YBX$61-SERIALNO':'OTHER','WF_YBX$22-T.BANKACNT':'UNSAVED'};
  const before=JSON.stringify(uc),sent=[];
  const $={getProjID:()=> 'WF_YBX',UC:{userData:uc,bindData:()=> 'TEST001'},ajax:o=>{
    sent.push(o);let result=definition;
    if(o.url==='loadDefinition.action?type=W'&&o.data.winno==='70')result=draftDefinition;
    else if(o.url.startsWith('commonQuery_autoComplete_f')){
      assert.equal(o.data['#61-serialno#'],'123');assert.equal(o.data['#0-userinfo.userid#'],'TEST001');
      const p=pay.find(p=>p.person_id===o.data.q);
      result=p.person_id+'|$|'+p.name+'>'+p.person_id+'>12345678>Bank>Branch/Code>KEY'+p.person_id;
      if(mode==='empty_bank_label')result=result.replace('>Bank>','>>');
      if(mode==='ambiguous')result+='$|$'+result;
      if(mode==='wrong_name')result=result.replace(p.name,'Other');
      if(mode==='protocol')result='invalid';
    }else if(o.url==='bankCheck_BankCheckDtl.action'){
      const data=JSON.parse(o.data.checkinfo);assert.equal(data.length,mixed?1:2);assert.equal(data[0].check_name,'Student A');assert.equal(data[0].check_opt_unino,'TEST001');
      assert.equal(data[0].check_bankno_md5,'KEYS001');assert.equal(data[0].check_branchcode,'Branch');
      result=mode==='bank_rejected'?'rejected':'12345';
    }else if(o.url==='common_callProc.action'){
      const ctx=JSON.parse(o.data.userData);
      if(o.data.procName==='$'+'f'.repeat(32)){assert.equal(ctx['WF_YBX$61-SERIALNO'],'123');result='pass';}
      else{
        assert.equal(mode,'bound_context');assert.equal(ctx['WF_YBX$101-T.SERIAL_NO'],'123');assert.equal(ctx['WF_YBX$101-MULTIROWS'],'123');assert.equal(ctx['WF_YBX$101-MULTICOUNT'],'1');
        assert(['$'+'c'.repeat(32),'$'+'d'.repeat(32)].includes(o.data.procName));
        result=o.data.procName==='$'+'c'.repeat(32)?'passlocal(0-erp_type:;0-vue_flag:N;0-update_lc_count:;0-need_turor:N;61-new_serialno:123;0-g0Serialno:123;61-lc_unikey:;pass)':'passlocal(0-YBX_WF_NAME:YBX_LC;101-t.serial_no:; 101-t.node_id:;61-payment_cache:validated;)';
      }
    }else if(o.url==='commonUpdate_responseButtonEvent.action'){
      let ctx=JSON.parse(o.data.userContext);
      if(mode==='native_wire'){
        assert.equal(ctx['61-SERIALNO'],'123');assert(!Object.hasOwn(ctx,'WF_YBX$61-SERIALNO'));assert(!Object.hasOwn(o.data,'userData'));
        assert.equal($.UC.userData,uc);
        assert.equal(ctx['WF_YBX$22-T.AMOUNT'],'4.00$|6.00');
        ctx=Object.fromEntries(Object.entries(ctx).map(([k,v])=>[k.startsWith('0-')||k.startsWith('WF_YBX$')?k:'WF_YBX$'+k,v]));
      }
      assert.equal(ctx['WF_YBX$61-SERIALNO'],'123');assert.equal(ctx['0-G0SERIALNO'],'123');
      if(['bound_multi','bound_context'].includes(mode)&&/proc0:/.test(o.data.cmd))assert.equal($.UC.userData['WF_YBX$61-SERIALNO'],'OTHER');
      if(mode==='bound_context'&&o.data.cmd.includes('check_func:"`$'+'e'.repeat(32)+'"'))return{done(fn){this.fn=fn;return this;},fail(){this.fn('pass');return this;}};
      if(mode==='bound_context'){assert(!Object.hasOwn(ctx,'WF_YBX$61-PAYMENT_CACHE'));assert.equal(ctx['0-YBX_WF_NAME'],'YBX_LC');assert(!Object.hasOwn(ctx,'WF_YBX$101-T.NODE_ID'));assert.deepEqual(JSON.parse(o.data.userData),ctx);}
      if(validate){
        assert(o.data.cmd.includes('check_func:"`$'+'b'.repeat(32)+'"'));
        assert(!/proc\d+:|data\d+:/.test(o.data.cmd));
        assert.equal(ctx['WF_YBX$22-T.AMOUNT'],'4.00$|6.00');
        const raw=mode==='validate_unknown'?'unrecognised validation message':'error:synthetic validation rejection';
        return{done(fn){this.fn=fn;return this;},fail(){this.fn(raw);return this;}};
      }
      if(mixed){assert.equal(ctx['WF_YBX$22-T.SNO'],'S001');assert.equal(ctx['WF_YBX$22-T.AMOUNT'],'4.00');assert.equal(ctx['WF_YBX$24-T.BANKSNAME'],'Company A$|Company B');assert.equal(ctx['WF_YBX$24-T.AMOUNT'],'3.00$|3.00');assert.equal(ctx['WF_YBX$24-T.TAXPAYER_ORD'],'resolved-0$|resolved-1');assert.equal(ctx['WF_YBX$24-MULTICOUNT'],'2');}
      else if(corporate){assert.equal(ctx['WF_YBX$24-T.BANKSNAME'],'Synthetic Company');assert.equal(ctx['WF_YBX$24-T.BANKACNT'],'123456789012');assert.equal(ctx['WF_YBX$24-T.AMOUNT'],'10.00');assert.equal(ctx['WF_YBX$24-T.TAXPAYER_ORD'],'native-original-id');assert.equal(ctx['WF_YBX$22-T.SNO'],mode==='corporate_zero_personal_prefill'?'TEST001':'');if(mode==='corporate_zero_personal_prefill')assert.equal(ctx['WF_YBX$22-T.AMOUNT'],'0.00');assert.equal(ctx['WF_YBX$61-BANKCHECK_ID'],'');}
      else{assert.equal(ctx['WF_YBX$22-T.SNO'],'S001$|S002');assert.equal(ctx['WF_YBX$22-T.AMOUNT'],'4.00$|6.00');
      assert.equal(ctx['WF_YBX$22-T.KEY'],'KEYS001$|KEYS002');assert.equal(ctx['WF_YBX$19-T.YT_AMT'],'10.00');assert.equal(ctx['WF_YBX$19-T.WT_AMT'],'0.00');
      assert.equal(ctx['WF_YBX$61-BANKCHECK_ID'],mode==='no_check'?'':'12345');
      assert.equal(ctx['WF_YBX$24-T.BANKSNAME'],mode==='inactive_defaults'?'Invoice issuer':mode==='blank_issuer_accounts'?'Valid issuer':'');
      if(mode==='blank_issuer_accounts'){assert.equal(ctx['WF_YBX$24-MULTICOUNT'],'1');assert.equal(ctx['WF_YBX$24-T.BANKACNT'],'122905939910401');}
      if(mode==='inactive_defaults')assert.equal(ctx['WF_YBX$24-T.AMOUNT'],'0.00');}
      if(mode==='timeout'||mode==='corporate_timeout')return{done(){return this;},fail(fn){fn({},'timeout');return this;}};
      result=mode==='unknown_response'?'synthetic unrecognised response':mode==='judge'?'judge:confirm':mode==='error'?'error:reject':'pass';
    }
    return{done(fn){this.fn=fn;return this;},fail(){this.fn(result);return this;}};
  }};
  $.userContext=$.UC;$.active=0;
  const c={case_id:'fixture',serial:'123',expected_userid:'TEST001',expected_amount:'10.00',payments:pay,
    payments_contract:{definition_sha256:hash,save_button:'SAVE',before_load_procs:definition.wins[0].beforeLoadProcs},contracts:Object.keys(fields).map(funcno=>({funcno}))};
  if(mode==='bound_multi')c.bound_procedures=true;
  if(mode==='native_wire'){
    c.bound_procedures=true;
    const generateCmd=function(check,procs,workflow,delta){
      const scope=$.page.list.MAIN.wins.map(w=>String(w.funcno));
      for(const[k,v]of Object.entries($.UC.userData)){
        if(k.startsWith('0-'))delta[k]=v;
        else if(k.startsWith('WF_YBX$61-'))delta[k.slice(7)]=v;
        else if(scope.includes(k.slice(7).split('-')[0]))delta[k]=v;
      }
      return this.command(check,procs,$.UC.userData,{});
    };
    $.page={btn:{generateCmd},idFunc:{getCurrPageKey:no=>no??'HOME'},mainWin:{HOME:'MAIN'},list:{MAIN:{wins:[{funcno:'999'}]}}};
    c.payments_contract.native_serializer_sha256=createHash('sha256').update(String(generateCmd)).digest('hex');
  }
  if(mode.startsWith('bound_context')){c.bound_procedures=true;const b=draftDefinition.wins[0].func_btns[0];c.draft_context_contract={schema:'ustc-existing-draft-context-contract-v1',definition_sha256:mode==='bound_context_changed_definition'?'0'.repeat(64):draftHash,button:'MODIFY',check_func:b.check_func,procs:b.procs};}
  if(mode==='corporate_wrong_account')original[24][0].BANKACNT='999999999999';
  if(mode==='corporate_wrong_branch')original[24][0].BANKNAME='Other';
  if(mode==='corporate_changed_account_nonzero'){original[24][0].BANKACNT='999999999999';original[24][0].AMOUNT='1.00';}
  if(mode==='corporate_changed_account_no_taxpayer'){original[24][0].BANKACNT='999999999999';original[24][0].TAXPAYER_ORD='';}
  if(mode==='corporate_duplicate_name'){original[24][0].BANKACNT='999999999999';original[24].push({...original[24][0]});}
  if(mode==='corporate_existing_amount')original[24][0].AMOUNT='2.00';
  if(mode==='corporate_personal_present')original[22][0].SNO='OTHER';
  if(mode==='corporate_zero_personal_prefill')Object.assign(original[22][0],{SNO:'TEST001',SNAME:'Operator',AMOUNT:'0.00',BANKACNT:'unchanged-account',KEY:'unchanged-key'});
  if(mode==='corporate_nonzero_personal_prefill')Object.assign(original[22][0],{SNO:'TEST001',AMOUNT:'1.00'});
  if(mode==='corporate_readonly')definition.funcs.find(f=>f.funcno==='24').formFields.find(f=>f.fieldname==='t.amount').readonly=true;
  if(mode==='definition')definition.wins[0].func_btns[0].pre_compute=true;
  if(mode==='other_payment')original[24][0].AMOUNT='1.00';
  if(mode==='foreign_recipient'){original[22][0].SNO='OTHER';original[22][0].AMOUNT='1.00';}
  if(mode==='inactive_defaults'){original[22][0].SNO='OTHER';original[22][0].SNAME='Other';original[22][0].AMOUNT='0.00';original[24][0].BANKSNAME='Invoice issuer';original[24][0].AMOUNT='0.00';}
  if(mode==='blank_issuer_accounts'){Object.assign(original[24][0],{BANKSNAME:'Valid issuer',BANKACNT:'122905939910401',BANKNAME:'308/Branch',AMOUNT:'0.00'});original[24].push({...original[24][0],BANKSNAME:'Blank issuer',BANKACNT:' ',BANKNAME:'/'});}
  if(mode==='missing_field')delete original[22][0].KEY;
  if(mode==='remark')pay[0].remark='中'.repeat(13);
  if(mode==='wrong_mode')pay[0].mode='corporate_transfer';
  if(mode==='amount')pay[0].amount='5.00';
  if(mode==='clr')original[19][0].CLR_AMT='1.00';
  if(['noop','noop_native_blank'].includes(mode)){
    original[19][0].WT_AMT='0';original[19][0].YT_AMT='10';
    original[22]=pay.map(p=>({SNO:p.person_id,SNAME:p.name,DEPART:'',CNT1:'12345678',BANKACNT:'12345678',BANKNAME:'Branch/Code',KEY:'KEY'+p.person_id,AMOUNT:String(Number(p.amount)),REMARK:p.remark||''}));
    if(mode==='noop_native_blank'){pay[0].remark='';original[22][0].REMARK=' ';}
  }
  const context=vm.createContext({performance,crypto:webcrypto,TextEncoder,window:{jQuery:$},location:{origin:'https://cwzh.ustc.edu.cn',pathname:'/YBX/main.jsp'},
    reimbursementCorporateBank:async(c,p)=>({branchcode:'123456789012',branchname:p.bank_name,requests:[]}),
    reimbursementCorporateResolve:async(c,b,binding,before)=>{before();b.target['24'][binding.row_index].TAXPAYER_ORD='resolved-'+binding.row_index;return {...binding,state:'accepted',taxpayer_ord:'resolved-'+binding.row_index}},
    reimbursementBusinessApi:async()=>({bill:{'t.status':mode==='approved'?'10':'-99','t.lc_finish':mode==='approved'?'T':'F'},requests:[],
      sections:Object.entries(original).map(([funcno,rows])=>({funcno,kind:'form',rows}))})});
  try{
    const plan=await vm.runInContext(source+'\nreimbursementPaymentsPrepare('+JSON.stringify(c)+')',context);
    if(mode==='native_wire')$.page.btn.command=vm.runInContext('ReimbursementNativeProtocol.command',context);
    assert(!sent.some(x=>['bankCheck_BankCheckDtl.action','commonUpdate_responseButtonEvent.action'].includes(x.url)));
    if(validate){
      const result=await vm.runInContext('reimbursementPaymentsValidate('+JSON.stringify(c)+')',context);
      assert.equal(sent.filter(x=>x.url==='commonUpdate_responseButtonEvent.action').length,1);
      assert(!sent.some(x=>x.url==='bankCheck_BankCheckDtl.action'||x.url==='common_callProc.action'));
      return result;
    }
    if(!write)return plan;
    if(mode==='drift')plan.bank_bindings[0].key='WRONG';
    const result=await vm.runInContext('reimbursementPaymentsSave('+JSON.stringify({...c,execute:mode!=='no_intent',expected_plan:plan})+')',context);
    const saves=sent.filter(x=>x.url==='commonUpdate_responseButtonEvent.action');
    assert.equal(saves.length,mode==='bound_context'?2:['drift','no_intent','noop','noop_native_blank','bank_rejected'].includes(mode)?0:1);
    if(corporate)assert(!sent.some(x=>x.url==='bankCheck_BankCheckDtl.action'||x.url.startsWith('commonQuery_autoComplete')));
    if(mode==='no_check')assert(!sent.some(x=>x.url==='bankCheck_BankCheckDtl.action'));
    return result;
  }finally{assert.equal(JSON.stringify(uc),before);}
}
(async()=>{
  for(const mode of ['different_command','throw','changed_source','wrong_identity']){
    const original={'0-USERINFO.USERID':'TEST001','0-G0SERIALNO':'OTHER'},$={UC:{userData:original},getProjID:()=> 'WF_YBX'};
    $.userContext=$.UC;
    const generateCmd=function(check,procs,workflow,delta){
      if(mode==='throw')throw Error('synthetic serializer failed');
      Object.assign(delta,{'61-SERIALNO':mode==='wrong_identity'?'OTHER':'123','0-G0SERIALNO':'123','0-USERINFO.USERID':'TEST001'});
      return 'different literal command';
    };
    $.page={btn:{generateCmd},idFunc:{getCurrPageKey:no=>no??'HOME'},mainWin:{HOME:'MAIN'},list:{MAIN:{wins:[{funcno:'999'}]}}};
    const originalPages=$.page.list;
    const c={serial:'123',expected_userid:'TEST001',payments_contract:{native_serializer_sha256:mode==='changed_source'?'0'.repeat(64):createHash('sha256').update(String(generateCmd)).digest('hex')}};
    const context=vm.createContext({crypto:webcrypto,TextEncoder,window:{jQuery:$}});
    vm.runInContext(source,context);
    const built={definition:{wins:[{funcno:'19'}]},context:{'0-USERINFO.USERID':'TEST001','0-G0SERIALNO':'123','WF_YBX$61-SERIALNO':'123'},save:{check_func:'',procs:[]}};
    context.built=built;context.config=c;
    const promise=vm.runInContext('reimbursementPaymentsWireComparison(built,config)',context);
    if(mode==='different_command'){const r=await promise;assert.equal(r.equivalent,false);assert.equal(r.page_context_restored,true);}
    else await assert.rejects(()=>promise);
    assert.equal($.UC.userData,original);assert.equal(original['0-G0SERIALNO'],'OTHER');
    assert.equal($.page.list,originalPages);
  }
  for(const mode of ['no_check','validate_unknown']){
    const r=await run(mode,false,true);
    assert.equal(r.system_write,false);assert.equal(r.save_dispatched,false);assert.equal(r.procedure_count,0);
    if(mode==='validate_unknown'){assert.equal(r.validation_response,'unrecognised validation message');assert.equal(r.validation_parse_error,'NATIVE_PROTOCOL_RESPONSE_UNKNOWN');}
    else{assert.equal(r.validation_result.accepted,false);assert.equal(r.validation_result.message,'synthetic validation rejection');}
  }
  await assert.rejects(()=>run('ok',false,true),/PAYMENTS_API_VALIDATION_SCOPE/);
  assert.equal((await run()).save_dispatched,false);
  const mixed=await run('mixed',true);assert.equal(mixed.state,'saved_independent_readback_required');assert.equal(mixed.corporate_resolution.length,2);
  const initialized=await run('bound_context',true);assert.equal(initialized.state,'saved_independent_readback_required');assert.equal(initialized.draft_initialization.length,2);assert(initialized.draft_initialization.every(p=>p.state==='accepted'));
  await assert.rejects(()=>run('bound_context_changed_definition'),/DRAFT_ENTRY_CHANGED/);
  for(const m of ['mixed_bad_total','mixed_duplicate_account','mixed_foreign'])await assert.rejects(()=>run(m));
  for(const mode of ['definition','other_payment','foreign_recipient','missing_field','remark','wrong_mode','amount','clr','ambiguous','wrong_name','protocol','approved'])await assert.rejects(()=>run(mode),mode);
  for(const mode of ['corporate_changed_account_nonzero','corporate_changed_account_no_taxpayer','corporate_duplicate_name','corporate_existing_amount','corporate_personal_present','corporate_nonzero_personal_prefill','corporate_readonly'])await assert.rejects(()=>run(mode));
  assert.equal((await run('corporate_zero_personal_prefill',true)).state,'saved_independent_readback_required');
  for(const mode of ['corporate_wrong_account','corporate_wrong_branch']){
    const result=await run(mode,true);assert.equal(result.state,'saved_independent_readback_required');
    assert.equal(result.corporate_bindings[0].resolve_required,false);assert.equal(result.corporate_resolution.length,0);
    assert.equal(result.corporate_bindings[0].taxpayer_ord,'native-original-id');
  }
  assert.equal((await run('corporate_timeout',true)).state,'unknown_save_readback_required');
  const unknown=await run('unknown_response',true);
  assert.equal(unknown.state,'unknown_save_readback_required');
  assert.equal(unknown.save_response.text,'synthetic unrecognised response');
  assert.equal(unknown.save_response.received,true);
  assert.equal((await run('timeout',true)).save_response,null);
  for(const mode of ['ok','no_check','corporate','inactive_defaults','inactive_internal','empty_bank_label','bound_multi','native_wire'])assert.equal((await run(mode,true)).state,'saved_independent_readback_required');
  await assert.rejects(()=>run('active_internal'),/PAYMENTS_API_OTHER_PAYMENT_PRESENT:994/);
  {const r=await run('blank_issuer_accounts',true);assert.equal(r.state,'saved_independent_readback_required');
   assert.equal(JSON.stringify(r.dropped_zero_remittance),JSON.stringify([{name:'Blank issuer',account:' ',bank:'/',amount:'0.00'}]));
   assert.equal(r.changes['24'].length,1);assert.equal(r.changes['24'][0].BANKSNAME,'Valid issuer');}
  for(const mode of ['timeout','judge','error','bank_rejected'])assert.equal((await run(mode,true)).state,'unknown_save_readback_required');
  for(const mode of ['drift','no_intent'])assert.equal((await run(mode,true)).state,'rejected_before_save');
  for(const mode of ['noop','noop_native_blank'])assert.equal((await run(mode,true)).state,'already_matches_readback_required');
  assert(!/\.click\s*\(|\.trigger\s*\(|dispatchEvent|eval\s*\(/.test(source));
  console.log('payments HTTP: unique native bank binding, multi-row wire, bank check, preserved other sections and unknown result passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
