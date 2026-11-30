const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const source=['finance_page_contract.js','finance_native_form.js','finance_native_protocol.js','finance_categories_api.js'].map(f=>fs.readFileSync(path.join(__dirname,'../tools',f),'utf8')).join('\n');
const guid='A'.repeat(32),row={group:'纸制品',group_key:'纸制品!P!1',subject:'30201',subject_name:'办公费',project:'F1',budget:'B1',amount:'91.00',parameters:'纸制品!P!1&30201&F1&B1'};
const plan={original:{categories:[row]},changes:{'纸制品!P!1':{subject:'3029901',subject_name:'学生活动费'}},definition_sha256:'pinned'};
const c={serial:'123',case_id:'fixture',expected_userid:'TEST001',funding:[{code:'F1'}],expense_categories:[{group:'纸制品',subject:'3029901',subject_name:'学生活动费',amount:'91.00',invoice_guids:[guid]}],categories_contract:{select_button:'select',save_button:'save',definition_sha256:'pinned'},expected_plan:plan};
async function run(options={}){
 const state={calls:0,queries:0,contexts:[],endpoints:[],payloads:[]};
 const context={'0-USERINFO.USERID':'TEST001','WF_YBX$61-SERIALNO':'OLD','0-G0SERIALNO':'OLD'};
 const proc='`$'+'a'.repeat(32)+':#61-serialno#';
 const ctx=vm.createContext({ReimbursementHttpValues:{moneyCents:v=>BigInt(Math.round(Number(v)*100))},
   createReimbursementHttp:()=>({contextCopy:()=>({data:context,set:(k,v)=>{context[(k.startsWith('0-')?'':'WF_YBX$')+k.toUpperCase()]=v;}}),post:async(endpoint,payload)=>{state.calls++;state.endpoints.push(endpoint);state.payloads.push(payload);state.contexts.push({...context});return state.calls===1?(options.raw||'passlocal(BXX_WEB:[{"bxx_web_30201"：""}];0-SPLIT_JJSUBJ_FLAG:Y;0-tks_info_main_title:发票信息;0-tks_info_title_pc_title:发票内容;)'):state.calls===2?(options.selected||'passlocal(61-xtype:纸制品!P!1&3029901 &F1&)'):'pass';}}),
   reimbursementAmountDefinition:async()=>({wins:[{winno:'213',beforeLoadProcs:[proc],grid_btns:[{btnguid:'select',check_func:'',procs:[proc]}],func_btns:[{btnguid:'save',check_func:'',procs:[proc]}]}]})});
 vm.runInContext(source,ctx);ctx.prepared=options.prepared||plan;
 vm.runInContext('reimbursementCategoriesPrepare=async()=>prepared',ctx);
 if(options.after){ctx.after=options.after;ctx.completed=()=>state.calls===3;vm.runInContext('reimbursementCategoriesPrepare=async()=>completed()?after:prepared',ctx);}
 ctx.query=async()=>{state.queries++;return ['30201','3029901'].map((subject,i)=>({'t.xtype':row.parameters,'t.amt':options.amount||'91.00','t.tk_guids':options.candidateIds||guid,'t.jj_subj':subject,'t.jj_subjname':i?'学生活动费':'办公费','t.select_flag':(state.calls>1?i===1:i===0)?'已选':''}));};
 vm.runInContext('reimbursementCategoriesQuery=query',ctx);ctx.config={...c,...options.config,bound_procedures:!!options.bound};
 const result=await vm.runInContext('reimbursementCategoriesSave(config)',ctx);return{result,state,context};
}
(async()=>{
 const good=await run();assert.equal(good.result.ok,true);assert.equal(good.state.calls,3);assert.equal(good.state.queries,2);
 assert.equal(good.state.contexts[1]['0-SPLIT_JJSUBJ_FLAG'],'Y');assert.equal(good.result.native_responses[0].updated_keys.length,4);
 assert.equal(good.state.contexts[2]['WF_YBX$61-XTYPE'],'纸制品!P!1&3029901 &F1&');
 const bound=await run({bound:true});assert.equal(bound.result.ok,true);
 assert.deepEqual(bound.state.endpoints,['common_callProc.action','common_callProc.action','common_callProc.action']);
 for(const payload of bound.state.payloads){const data=JSON.parse(payload.userData);assert.equal(data['WF_YBX$61-SERIALNO'],'123');assert.equal(data['0-G0SERIALNO'],'123');assert.equal(data['0-USERINFO.USERID'],'TEST001');assert.equal(payload.projid,'WF_YBX');assert.equal(payload.procName,'$'+'a'.repeat(32));assert.equal(payload.cmd,undefined);}
 const boundRejected=await run({bound:true,selected:'judge:confirm'});assert.equal(boundRejected.result.ok,false);assert.equal(boundRejected.state.calls,2);assert.equal(boundRejected.result.failed_phase,'select');
 for(const selected of ['passlocal(61-xtype:别组!P!1&3029901&F1&)','passlocal(61-xtype:纸制品!P!1&30201&F1&)','passlocal(61-xtype:纸制品!P!1&3029901&OTHER&)']){
   const bad=await run({selected});assert.equal(bad.result.ok,false);assert.equal(bad.result.failed_phase,'select');assert.equal(bad.state.calls,2);
 }
 for(const raw of ['passlocal(0-userinfo.userid:OTHER)','passlocal(61-serialno:OTHER)','judge:confirm','passlocal(0-SPLIT_JJSUBJ_FLAG:Y;0-SPLIT_JJSUBJ_FLAG:N)','passlocal(0-SPLIT_JJSUBJ_FLAG:Y:N)','passlocal(BXX_WEB:[{"__proto__"：""}])']){
   const bad=await run({raw});assert.equal(bad.result.ok,false);assert.equal(bad.result.failed_phase,'initialize');assert.equal(bad.state.calls,1);assert.equal(bad.state.queries,0);
   assert.equal(bad.context['WF_YBX$61-SERIALNO'],'123');assert.equal(bad.context['WF_YBX$61-XTYPE'],row.parameters);
 }
 const drift=await run({amount:'92.00'});assert.equal(drift.result.ok,false);assert.equal(drift.state.calls,1);assert.equal(drift.result.error,'CATEGORIES_API_COMPLETE_GROUP_CHANGED');
 const scopeContext=vm.createContext({ReimbursementHttpValues:{moneyCents:n=>BigInt(Math.round(Number(n.replace(/,/g,''))*100))}});
 vm.runInContext(source,scopeContext);
 const plans=[{group_key:'a',invoice_guids:['X'],amount:'1234.00'},{group_key:'b',invoice_guids:['Y'],amount:'99.00'}];
 const original={categories:[{group_key:'a',amount:'1,234.00'},{group_key:'b',amount:'99.00'}],invoices:[{'t.tk_guid':'X','t.tk_total_amt':'1234'},{'t.tk_guid':'Y','t.tk_total_amt':'99'}]};
 const scope=(ids,origin=original,items=plans)=>scopeContext.reimbursementCategoryGuidScope([{'t.tk_guids':ids}],origin,items,items[0]);
 assert.equal(scope('X'),'group');assert.equal(scope('Y,X'),'claim');assert.equal(scope('X,Z'),null);
 assert.equal(scope('X,Y',original,[{...plans[0],invoice_guids:['Y']},{...plans[1],invoice_guids:['X']}]),null);
 assert.equal(scope('X,Y',{...original,invoices:[original.invoices[0],{...original.invoices[1],'t.tk_total_amt':'1234'}]}),null);
 const familyAmounts={X:{face:'12.00',claim:'11.70'},Y:{face:'5.00',claim:'5.00'},Z:{face:'20.00',claim:'20.00'}};
 const family={group_key:'a',invoice_guids:['X','Y'],family_scope:{a:['X','Y'],b:['Z']}};
 const witnessed={bill:{'t.total_amt':'36.70'},categories:[
   {...row,group_key:'a',amount:'16.70'},
   {...row,group_key:'b',amount:'20.00',subject:'30202'},
 ],invoices:Object.entries(familyAmounts).map(([id,a])=>({'t.tk_guid':id,'t.tk_total_amt':a.face}))};
 const familyCheck=(ids,p=family,a=familyAmounts,origin=witnessed)=>
   scopeContext.reimbursementCategoryGuidScope([{'t.tk_guids':ids}],origin,[p],p,a);
 assert.equal(familyCheck('Z,X,Y'),'family');
 assert.equal(familyCheck('X,Y'),null);
 assert.equal(familyCheck('Z,X,Y',{...family,invoice_guids:['X','Z']}),null);
 assert.equal(familyCheck('Z,X,Y',family,{...familyAmounts,X:{face:'12.00',claim:'12.00'}}),null);
 const ambiguousAmounts={X:{face:'5.00',claim:'5.00'},Y:{face:'5.00',claim:'5.00'},Z:{face:'5.00',claim:'5.00'}};
 const ambiguous={...witnessed,bill:{'t.total_amt':'15.00'},
   categories:witnessed.categories.map((r,i)=>({...r,amount:i?'5.00':'10.00'})),
   invoices:Object.keys(ambiguousAmounts).map(id=>({'t.tk_guid':id,'t.tk_total_amt':'5.00'}))};
 assert.equal(familyCheck('X,Y,Z',family,ambiguousAmounts,ambiguous),null);
 const familySecond={...row,group_key:'纸制品!P!2',subject:'30202',amount:'90.00',parameters:'纸制品!P!2&30202&F1&B1'};
 const familyOriginal={bill:{'t.total_amt':'181.00'},categories:[row,familySecond],basic:[],invoices:[
   {'t.tk_guid':guid,'t.tk_total_amt':'91.30'}, {'t.tk_guid':'Y','t.tk_total_amt':'90.00'},
 ]};
 const familyPlan={...c.expense_categories[0],group_key:row.group_key,
   family_scope:{[row.group_key]:[guid],[familySecond.group_key]:['Y']}};
 const familyPrepared={...plan,original:familyOriginal};
 // 选项模拟收到同名两组的GUID。检查选择请求仅携带已核实的目标票。
 const familyAfter={...familyPrepared,original:{...familyOriginal,categories:[
   {...row,subject:'3029901',subject_name:'学生活动费',parameters:'纸制品!P!1&3029901&F1&B1'},familySecond,
 ]}};
 const familyRun=await run({bound:true,candidateIds:guid+',Y',prepared:familyPrepared,after:familyAfter,config:{
   expected_plan:familyPrepared,expense_categories:[familyPlan],
   category_claim_amounts:{[guid]:{face:'91.30',claim:'91.00'},Y:{face:'90.00',claim:'90.00'}},
 }});
 assert.equal(familyRun.result.ok,true,familyRun.result.error);
 assert.equal(familyRun.state.calls,3);
 assert.equal(familyRun.state.contexts[1]['WF_YBX$305-T.TK_GUIDS'],guid);
 const groups=['a','b'].map((group_key,i)=>({...row,group_key,amount:plans[i].amount,parameters:group_key+'&30201&F1&B1'}));
 const before={bill:{serial:'123'},basic:[],invoices:original.invoices,categories:groups};
 const wanted=[{...plans[0],subject:'30202',subject_name:'印刷费'},plans[1]];
 const after={...before,categories:[{...groups[0],subject:'30202',subject_name:'印刷费',parameters:'a&30202&F1&B1'},groups[1]]};
 const checked=observed=>scopeContext.reimbursementCategorySavedGroups(before,observed,wanted,[{group_key:'a'}]);
 assert.equal(checked(after),true);
 assert.equal(checked({...after,categories:[...after.categories.slice(0,1),{...groups[1],amount:'50.00'}]}),false);
 console.log('categories save: native local initialization, unchanged identity, exact group and select/readback/save sequence passed');
})().catch(e=>{console.error(e);process.exit(1);});
