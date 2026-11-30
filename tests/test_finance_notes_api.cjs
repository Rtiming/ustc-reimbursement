const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path'),vm=require('node:vm'),{webcrypto}=require('node:crypto');
const code=['finance_page_contract.js','finance_http.js','finance_business_api.js','finance_native_protocol.js','finance_native_form.js','finance_notes_api.js'].map(n=>fs.readFileSync(path.join(__dirname,'../tools',n),'utf8')).join('\n');
const canonical=v=>Array.isArray(v)?v.map(canonical):v&&typeof v==='object'?Object.fromEntries(Object.keys(v).sort().map(k=>[k,canonical(v[k])])):v;
async function fixture(mode='ok') {
  const fields=[{fieldname:'t.spec_response',readonly:false,nullable:true,maxlen:'200'},
    {fieldname:'t.SPEC_FILE',readonly:false,nullable:true},{fieldname:'t.hidden',hidden:true,readonly:true,nullable:true}];
  if(['attachment','repair','repair_drift'].includes(mode))Object.assign(fields[1],{inputtype:'uploadfile',needTransPic:'false',includeMD5Code:'true',includebase64code:'false'});
  const form={funcno:'76',bindSql:'$'+'3'.repeat(32)+'|#61-serialno#,#61-XTYPE#,#0-userinfo.userid#',formFields:fields,typeMap:{},formhtml:'<tr groupname="0"><td>#t.spec_response#</td><td>#t.SPEC_FILE#</td></tr>'};
  const def={wins:[{winno:54,beforeLoadProcs:['`$58b694abd964e33c1568b2b7c762a9dc:#61-XTYPE#;#61-serialno#;#0-userinfo.userid#'],
    func_btns:[{btnguid:'SAVE',procs:['`$c784c0ff6c5f38026555458522455704:#76-t.spec_response#;#76-t.SPEC_FILE#;#76-t.hidden#;#61-serialno#'],check_func:''}]}],funcs:[form],funcMap:{},actMap:{}};
  const hash=Buffer.from(await webcrypto.subtle.digest('SHA-256',new TextEncoder().encode(JSON.stringify(canonical(def))))).toString('hex');
  const billcols=['t.serial_no','t.REQ_INFO','t.status','t.status_name','t.total_amt','t.abst','t.lc_finish'];
  const data={'0-USERINFO.USERID':'TEST001','WF_YBX$61-SERIALNO':'OTHER'},sent=[];let saveCalls=0,bindings=0;
  const $={getProjID:()=> 'WF_YBX',UC:{bindData:()=> 'TEST001',userData:data},ajax:o=>{
    sent.push(o);let result;
    if(o.url.startsWith('loadDefinition'))result=o.data.winno==='70'?{wins:[],funcs:[{funcno:101,tablenames:'(@{ybx_query_pc_package.wf_query_main_list_v1:#99-year#})',multifields:'t.serial_no',colModel:billcols.map(name=>({name}))}]}:def;
    else if(o.url.startsWith('commonQuery'))result={records:1,page:1,total:1,rows:[{cell:['10001','TEST001-Test',mode==='approved'?'10':'-99','Draft','120.00','Test',mode==='approved'?'T':'F']}]};
    else if(o.url==='common_bindSQLDataBackend.action') {
      const item=mode==='item'?'InvBuyCodeError':mode==='scoped'?'维修费':'33';
      assert(o.data.cvstr.includes('#61-XTYPE#::'+item+'&'+item));
      bindings++;result=JSON.stringify([{SPEC_RESPONSE:mode==='drift'&&bindings>1?'Changed':mode==='item'?'':'Old',SPEC_FILE:mode==='item'?'':'KEEP-ATTACHMENT',HIDDEN:'KEEP-HIDDEN',SPEC_TYPE:item,SPEC_GUID:item}]);
    } else if(o.url==='common_callProc.action'&&o.data.procName==='$c784c0ff6c5f38026555458522455704'){saveCalls++;const ctx=JSON.parse(o.data.userData);
      if(mode==='item'){assert.equal(ctx['WF_YBX$61-XTYPE'],'InvBuyCodeError&InvBuyCodeError');assert.equal(ctx['WF_YBX$76-T.SPEC_RESPONSE'],'New');assert.equal(ctx['WF_YBX$76-T.SPEC_FILE'],'');}
      else assert.equal(ctx['WF_YBX$76-T.SPEC_FILE'],['attachment','repair'].includes(mode)?(mode==='repair'?'':'KEEP-ATTACHMENT|')+'A'.repeat(32)+'&support.pdf&.pdf&WF_YBX':'KEEP-ATTACHMENT');assert.equal(ctx['WF_YBX$76-T.HIDDEN'],'KEEP-HIDDEN');result='pass';
    }else result=mode==='bad_init'?'judge:requires user':'passlocal(61-SPEC_DES:0)';
    return {done(fn){this.fn=fn;return this;},fail(fn){if(mode==='timeout'&&saveCalls)fn({status:0},'timeout');else this.fn(result);return this;}};
  }};
  const ctx=vm.createContext({window:{jQuery:$},performance,Date,TextEncoder,crypto:webcrypto,location:{origin:'https://cwzh.ustc.edu.cn',pathname:'/YBX/main.jsp'}});vm.runInContext(code,ctx);
  const c={case_id:'fixture',serial:'10001',expected_userid:'TEST001',expected_amount:'120.00',
    contracts:[{winno:'54',funcno:'76',bindSql:'$'+'3'.repeat(32)+'|#61-serialno#,#61-XTYPE#,#0-userinfo.userid#'}],
    notes_contract:{winno:'54',funcno:'76',xtype:'33&33',initialization_keys:['61-SPEC_DES','61-SPEC_OPTIONS','61-write_isnull','61-upload_isnull','61-option_isnotnull'],save_button:'SAVE',definition_sha256:hash},
    explanations:{general:mode==='long'?'x'.repeat(201):'New',card_notes:[],record_only:mode==='record_only'}};
  if(mode==='item'||mode==='item_attachment'||mode==='item_bad')c.notes_xtype=mode==='item_bad'?'Foo&Bar':'InvBuyCodeError&InvBuyCodeError';
  if(mode==='item_attachment')c.attachment_items=[{filecode:'A'.repeat(32),meta:{name:'support.pdf'}}];
  if(['attachment','repair','repair_drift'].includes(mode))c.attachment_items=[{filecode:'A'.repeat(32),meta:{name:'support.pdf'}}];
  if(['repair','repair_drift'].includes(mode))c.attachment_ref_repair={expected_original:mode==='repair_drift'?'OTHER':'KEEP-ATTACHMENT'};
  if(mode==='scoped'){
    const read=await vm.runInContext('reimbursementBusinessApi('+JSON.stringify({...c,action:'bill-read',domain:'notes',notes_xtype:'维修费&维修费'})+')',ctx);
    assert.equal(read.notes_xtype,'维修费&维修费');assert.equal(read.sections[0].rows[0].SPEC_TYPE,'维修费');assert.equal(saveCalls,0);return read;
  }
  const prepare=await vm.runInContext('reimbursementNotesPrepare('+JSON.stringify(c)+')',ctx);
  const save=await vm.runInContext('reimbursementNotesSave('+JSON.stringify({...c,execute:true,expected_plan:Object.fromEntries(['original','changes','scope','definition_sha256'].map(k=>[k,prepare[k]]))})+')',ctx);
  assert.equal(data['WF_YBX$61-SERIALNO'],'OTHER');return{prepare,save,sent,saveCalls};
}
(async()=>{
  await fixture('scoped');
  const item=await fixture('item');assert.equal(item.saveCalls,1);assert.equal(item.prepare.scope.xtype,'InvBuyCodeError&InvBuyCodeError');assert.deepEqual(Object.keys(item.prepare.changes),['t.spec_response']);
  await assert.rejects(()=>fixture('item_attachment'),/NOTES_API_ITEM_ATTACHMENT_SCOPE/);await assert.rejects(()=>fixture('item_bad'),/NOTES_API_ITEM_SCOPE/);
  const attachment=await fixture('attachment');assert.equal(attachment.saveCalls,1);assert(attachment.prepare.changes['t.SPEC_FILE'].startsWith('KEEP-ATTACHMENT|'));
  const repair=await fixture('repair');assert.equal(repair.saveCalls,1);assert(!repair.prepare.changes['t.SPEC_FILE'].includes('KEEP-ATTACHMENT'));await assert.rejects(()=>fixture('repair_drift'));
  const good=await fixture();assert.equal(good.saveCalls,1);assert(good.save.save_dispatched);assert.deepEqual(Object.keys(good.prepare.changes),['t.spec_response']);
  const skipped=await fixture('record_only');assert.equal(skipped.saveCalls,0);assert(skipped.save.requires_readback);
  for(const mode of ['approved','drift']){const r=await fixture(mode);assert.equal(r.saveCalls,0);assert.equal(r.save.state,'rejected_before_save');}
  const unknown=await fixture('timeout');assert.equal(unknown.saveCalls,1);assert.equal(unknown.save.state,'unknown_save_readback_required');
  for(const mode of ['long','bad_init'])await assert.rejects(()=>fixture(mode));
  assert(!/\.click\s*\(|\.trigger\s*\(|dispatchEvent|eval\s*\(/.test(code));
  console.log('notes API: pinned definition, original attachments, record-only, draft guard, drift, single save and unknown without retry passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
