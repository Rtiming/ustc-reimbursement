const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const code=['finance_page_contract.js', 'finance_domestic_allowance_api.js'].map(n=>fs.readFileSync(require('node:path').join(__dirname,'../tools',n),'utf8')).join('\n');
async function fixture(){
 let writes=0,fail=false;
 const box={window:{},ReimbursementNativeForm:{canonical:x=>x},ReimbursementNativeProtocol:{command:()=>'{fixed}'},ReimbursementHttpValues:{moneyCents:x=>BigInt(String(x).replace('.',''))}};
 vm.createContext(box);vm.runInContext(code,box);
 box.ReimbursementHttpValues.decode=x=>x;box.reimbursementExpandFormRows=(form,rows)=>rows;
 const itineraryDefinition={wins:[{winno:'354'}],funcs:[{funcno:'490',tablenames:'@{ybx_query_pc_package.wfp_query_xclr_members_v1:#61-serialno#;#0-userinfo.userid#}@ t',needcount:false,colModel:['t.sname','t.sno','t.skey','t.tk_guid'].map(name=>({name}))},{funcno:'492',bindSql:'$711313053a9fc0e735f024e4499ac877|#61-serialno#,#490-MultiRows#,#0-userinfo.userid#,#61-xcrid#',multiRec:true}]};
 const scope={source_plan:{people:[{id:'S1',name:'甲'}]},expected_guids:['A'.repeat(32)]};
 for(const mode of ['ok','truncated','duplicate','injected_key','missing_person','foreign_invoice']){
  const context={},set=(k,v)=>{context[k]=v},calls=[];
  const members=[{cell:['甲','S1',mode==='injected_key'?'x$$y':'member1','']}];
  if(mode==='duplicate')members.push(members[0]);if(mode==='missing_person')members[0].cell[1]='OTHER';
  const http={post:async(endpoint,data)=>{calls.push(endpoint);assert.equal(endpoint,'commonQuery_doQuery.action?funcno=490&projid=WF_YBX');assert.equal(JSON.parse(data.userData)['490-COND'],'');return{page:1,total:mode==='truncated'?2:1,rows:members}}};
  const init=async win=>{assert.equal(win.winno,'354');assert.equal(context['490-MultiRows'],'member1');context['61-xcrid']='native-derived';};
  const bind=async form=>{assert.equal(form.funcno,'492');assert.equal(context['61-xcrid'],'native-derived');return{rows:[{STARTCITY:'甲城',ENDCITY:'乙城',TK_GUID:(mode==='foreign_invoice'?'B':'A').repeat(32)}]}};
  const run=()=>box.reimbursementDomesticItineraryInspect(scope,itineraryDefinition,http,context,set,bind,init);
  if(mode==='ok'){const r=await run();assert.equal(r[0].person_id,'S1');assert.equal(r[0].rows[0].ENDCITY,'乙城');assert.equal(calls.length,1);}
  else await assert.rejects(run);
 }
 const prepared={ok:true,bill:{serial:'1'},before_allowances:[],used_rows:[],person:{SNO:'S1'},trips:[{STARTDATE:'2026-07-03'}],originalTrip:{},originalPerson:{},definition_sha256:'sha'};
 box.built={report:prepared,native:{form:{typeMap:{}},value:{funcs:[{funcno:'493',typeMap:{}}]},save:{check_func:'',procs:['fixed']}},context:{},http:{post:async()=>{writes++;if(fail)throw Error('lost');return'pass';}}};
 vm.runInContext('reimbursementDomesticTripBuild=async()=>built',box);
 const c={case_id:'case',serial:'1',expected_userid:'U1',token:'intent',execute:true,pending_registered:true,person:{id:'S1'},prepared};
 await assert.rejects(()=>box.reimbursementDomesticTripSave({...c,execute:false}),/PENDING/);assert.equal(writes,0);
 await assert.rejects(()=>box.reimbursementDomesticTripSave({...c,prepared:{...prepared,trips:[]}}),/CHANGED/);assert.equal(writes,0);
 let r=await box.reimbursementDomesticTripSave(c);assert.equal(r.ok,true);assert.equal(writes,1);
 await assert.rejects(()=>box.reimbursementDomesticTripSave(c),/ORIGINAL/);assert.equal(writes,1);
 fail=true;r=await box.reimbursementDomesticTripSave({...c,token:'unknown'});assert.equal(r.ok,false);assert.equal(r.save_dispatched,true);assert.equal(r.state,'save_result_unknown');
 await assert.rejects(()=>box.reimbursementDomesticTripSave({...c,token:'unknown'}),/ORIGINAL/);assert.equal(writes,2);
 const rows=[{'t.sno':'S1','t.sname':'甲','t.startdate':'2026-07-03 00:00:00','t.staydays':'9'}],entries=[{person_id:'S1',name:'甲',date:'2026-07-03'},{person_id:'S1',name:'甲',date:'2026-07-11'}];
 assert.equal(box.reimbursementDomesticAllowanceAssignments(rows,entries)[0].length,2);
 assert.throws(()=>box.reimbursementDomesticAllowanceAssignments([...rows,...rows],entries),/NOT_UNIQUE/);
 assert.throws(()=>box.reimbursementDomesticAllowanceAssignments(rows,[{...entries[0],date:'2026-07-12'}]),/NOT_UNIQUE/);
 const edit={...prepared,rows:rows,row_index:0,original:{HSBT_AMT:'900'},target:{HSBT_AMT:'200'},entries,expected_after:'13226.57',init_raw:'pass'};
 box.built.report=edit;vm.runInContext('reimbursementDomesticAllowanceEditBuild=async()=>built',box);fail=false;
 const ec={...c,token:'edit',prepared:edit,row_index:0};
 await assert.rejects(()=>box.reimbursementDomesticAllowanceEditSave({...ec,prepared:{...edit,target:{HSBT_AMT:'900'}}}),/CHANGED/);assert.equal(writes,2);
 r=await box.reimbursementDomesticAllowanceEditSave(ec);assert.equal(r.ok,true);assert.equal(writes,3);
 await assert.rejects(()=>box.reimbursementDomesticAllowanceEditSave(ec),/ORIGINAL/);assert.equal(writes,3);
}
fixture().then(()=>console.log('domestic allowance: source drift, explicit pending, original-only and unknown-result guards passed'));
