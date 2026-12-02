const assert=require('node:assert/strict'),fs=require('fs'),vm=require('vm'),crypto=require('crypto');
const source=['finance_page_contract.js','finance_http.js','finance_native_form.js','finance_native_protocol.js','finance_returned_api.js'].map(n=>fs.readFileSync('tools/'+n,'utf8')).join('\n');
const canonical=v=>Array.isArray(v)?v.map(canonical):v&&typeof v==='object'?Object.fromEntries(Object.keys(v).sort().map(k=>[k,canonical(v[k])])):v;
function fixture(mode='ok'){
 const button={btnguid:'modify',caption:'修改',check_func:'`$'+'a'.repeat(32)+':#101-MultiRows#;#101-MultiCount#;#0-userinfo.userid#',procs:['`$'+'b'.repeat(32)+':#101-MultiRows#;#0-userinfo.userid#']};
 const closeButton={btnguid:'close_wf',caption:'修改关闭 流程',check_func:'',procs:['`$'+'c'.repeat(32)+':#101-t.uni_key#;#101-t.serial_no#;#0-userinfo.userid#'],wf_enabled:true,wf_state:'close'};
 const d={wins:[{winno:71,func_btns:[button,closeButton]}],funcs:[],funcMap:{},actMap:{}};
 const is508=mode.startsWith('node508');
 let bill={'t.serial_no':'123','t.REQ_INFO':(mode==='other'?'OTHER':'TEST001')+'-测试','t.total_amt':'3700.00','t.status':mode==='submitted'?'1':is508?'-2':'-3','t.node_id':is508?'508':'578','t.wf_name':'YBX_LC','t.uni_key':'123456','t.basetable_key':'123','t.project_id':'WF_YBX','t.lc_finish':'F','t.bx_type':'1'},writes=0,closeWrites=0;
 let row={'t.tk_guid':'a'.repeat(32),'t.serial_no':'123','t.tk_total_amt':'3700.00','t.status_name':is508?'申请人':'流程已退回'};
 let approvalRows=is508?[{'t.serial_no':'123','t.node_id':'508'}]:[];
 const historyRows=mode==='node508_already_approved'
  ?[{'t.node_id':'449','t.node_name':'证明人','t.operator':'','t.appinfo':'OTHER-T','t.op_comment':'','t.op_date':'2026-12-02 10:00:02'},{'t.node_id':'508','t.node_name':'预约流程-申请人','t.operator':'TEST001','t.appinfo':'-','t.op_comment':'同意','t.op_date':'2026-12-02 10:00:01'},{'t.node_id':'513','t.node_name':'预约流程-起点活动','t.operator':'TEST001','t.appinfo':'-','t.op_comment':'申请人提交申请','t.op_date':'2026-12-02 10:00:00'}]
  :[{'t.node_id':'508','t.node_name':'预约流程-申请人','t.operator':'','t.appinfo':'TEST001-测试','t.op_comment':'','t.op_date':'2026-12-02 10:00:01'},{'t.node_id':'513','t.node_name':'预约流程-起点活动','t.operator':'TEST001','t.appinfo':'-','t.op_comment':'申请人提交申请','t.op_date':'2026-12-02 10:00:00'}];
 const user={'0-USERINFO.USERID':'TEST001','0-USERINFO.USERNAME':'合成','WF_YBX$61-SERIALNO':'OTHER'},before=JSON.stringify(user);
 const $={getProjID:()=> 'WF_YBX',UC:{userData:user,bindData:()=> 'TEST001'},ajax:o=>({done(fn){this.fn=fn;return this},fail(){
  if(o.url.startsWith('loadDefinition'))this.fn(d);else {
   writes++;
   if(mode==='timeout')return this;
   if(o.data.cmd.includes('wfState:"close"')){
    closeWrites++;
    if(mode==='node508_close_fail'){this.fn('error:close failed');return this;}
    if(mode!=='node508_instance_stuck')bill={...bill,'t.node_id':'','t.uni_key':'','t.basetable_key':''};
    if(mode!=='node508_queue_stuck')approvalRows=[];
    this.fn('pass');return this;
   }
   if(mode==='judge'&&!o.data.cmd.includes('check_func:"escape"')){this.fn('judge:如您需要修改，将会使报销单进入草稿状态，需重新提交后进入流程审批');return this;}
   bill={...bill,'t.status':'-99'};
   if(is508){
    const badUni=mode==='node508_bad_uni'?'999999':'123456';
    this.fn('passlocal(0-erp_type:;0-update_lc_count:;61-new_serialno:123;pass)passlocal(0-YBX_WF_NAME:YBX_LC              ;0-update_lc_count:1;101-t.project_id:WF_YBX;101-t.wf_name:YBX_LC;101-t.uni_key:'+badUni+'; 101-t.node_id:508;101-t.BASETABLE_KEY:123;101-t.serial_no:123;)');
    return this;
   }
   bill={...bill,'t.node_id':'','t.wf_name':'','t.uni_key':''};
   this.fn('passlocal(61-serialno:123;0-update_lc_count:0)');
  }return this;}})};
 const ctx=vm.createContext({performance,crypto:crypto.webcrypto,TextEncoder,window:{jQuery:$},location:{origin:'https://cwzh.ustc.edu.cn',pathname:'/YBX/main.jsp'},reimbursementBusinessApi:async c=>{
  if(c.action==='approvals-list')return {ok:true,complete:true,rows:[...approvalRows],requests:[]};
  if(c.domain==='submission')return {ok:true,complete:true,serial:c.serial,expected_userid:c.expected_userid,bill:{...bill},sections:[{funcno:'1816',complete:true,rows:historyRows}],requests:[]};
  return {ok:true,complete:true,serial:c.serial,expected_userid:c.expected_userid,bill:{...bill},sections:[{funcno:'533',complete:true,rows:[{...row}]}],requests:[]};
 }});
 vm.runInContext(source,ctx);
 const c={case_id:'fixture',serial:'123',expected_userid:'TEST001',expected_amount:'3700.00',expected_guids:[row['t.tk_guid']],submission_contracts:[{funcno:'1816'}],approval_contracts:[{funcno:'105'}],returned_contract:{button,close_workflow_button:closeButton,definition_sha256:crypto.createHash('sha256').update(JSON.stringify(canonical(d))).digest('hex')},execute:true,pending_registered:true,token:'one-intent'};
 return {ctx,c,writes:()=>writes,closeWrites:()=>closeWrites,bill:()=>bill,mutateBill:v=>{bill={...bill,...v}},mutateRow:v=>{row={...row,...v}},unchanged:()=>assert.equal(JSON.stringify(user),before)};
}
(async()=>{
 for(const mode of ['other','submitted']){const f=fixture(mode);await assert.rejects(()=>f.ctx.reimbursementReturnedPrepare(f.c));assert.equal(f.writes(),0);}
 const f=fixture();f.c.prepared=await f.ctx.reimbursementReturnedPrepare(f.c);assert.equal(f.writes(),0);
 assert.equal((await f.ctx.reimbursementReturnedOpen(f.c)).ok,true);assert.equal(f.writes(),1);
 f.mutateRow({'t.status_name':'已保存草稿'});assert.equal((await f.ctx.reimbursementReturnedReadback(f.c)).original_serial_preserved,true);
 await assert.rejects(()=>f.ctx.reimbursementReturnedOpen(f.c));assert.equal(f.writes(),1);f.unchanged();
 f.mutateRow({'t.tk_total_amt':'1500.00'});await assert.rejects(()=>f.ctx.reimbursementReturnedReadback(f.c),/INVOICES_CHANGED/);
 for(const change of [{'t.status':'-99'},{'t.node_id':'449'},{'t.total_amt':'1500.00'},{'t.bx_type':'2'}]){const x=fixture();x.mutateBill(change);await assert.rejects(()=>x.ctx.reimbursementReturnedPrepare(x.c));assert.equal(x.writes(),0);}
 const x=fixture();x.c.prepared=await x.ctx.reimbursementReturnedPrepare(x.c);x.mutateRow({'t.tk_total_amt':'4000.00'});await assert.rejects(()=>x.ctx.reimbursementReturnedOpen(x.c),/SOURCE_CHANGED/);assert.equal(x.writes(),0);
 const j=fixture('judge');j.c.prepared=await j.ctx.reimbursementReturnedPrepare(j.c);const first=await j.ctx.reimbursementReturnedOpen(j.c);assert.equal(first.ok,false);assert.equal(j.bill()['t.status'],'-3');
 const confirm={...j.c,action:'returned-confirm',token:'confirm',confirmation:{native_response:first.native_response}};
 assert.equal((await j.ctx.reimbursementReturnedOpen(confirm)).ok,true);assert.equal(j.writes(),2);assert.equal((await j.ctx.reimbursementReturnedReadback(confirm)).original_serial_preserved,true);
 // 申请人508节点(-2/508)未审批单据经“修改”+“修改关闭 流程”回到草稿并独立核实待审队列清空
 const n508=fixture('node508');n508.c.prepared=await n508.ctx.reimbursementReturnedPrepare(n508.c);assert.equal(n508.writes(),0);
 const n508Res=await n508.ctx.reimbursementReturnedOpen(n508.c);assert.equal(n508Res.ok,true);assert.equal(n508Res.update_lc_count,1);assert.equal(n508Res.close_workflow_dispatched,true);assert.equal(n508.writes(),2);assert.equal(n508.closeWrites(),1);
 n508.mutateRow({'t.status_name':'草稿'});const n508Rb=await n508.ctx.reimbursementReturnedReadback(n508.c);assert.equal(n508Rb.pending_approval_cleared,true);n508.unchanged();
 // 已过申请人节点的508或非508节点不得通过-2分支回草稿
 const approved=fixture('node508_already_approved');await assert.rejects(()=>approved.ctx.reimbursementReturnedPrepare(approved.c),/APPLICANT_NODE_NOT_PENDING/);assert.equal(approved.writes(),0);
 const otherNode=fixture('node508');otherNode.mutateBill({'t.node_id':'449'});await assert.rejects(()=>otherNode.ctx.reimbursementReturnedPrepare(otherNode.c));assert.equal(otherNode.writes(),0);
 const badUni=fixture('node508_bad_uni');badUni.c.prepared=await badUni.ctx.reimbursementReturnedPrepare(badUni.c);const badUniRes=await badUni.ctx.reimbursementReturnedOpen(badUni.c);assert.equal(badUniRes.ok,false);assert.equal(badUni.closeWrites(),0);
 const closeFail=fixture('node508_close_fail');closeFail.c.prepared=await closeFail.ctx.reimbursementReturnedPrepare(closeFail.c);const closeFailRes=await closeFail.ctx.reimbursementReturnedOpen(closeFail.c);assert.equal(closeFailRes.ok,false);assert.equal(closeFailRes.state,'close_workflow_unconfirmed');
 const stuck=fixture('node508_queue_stuck');stuck.c.prepared=await stuck.ctx.reimbursementReturnedPrepare(stuck.c);await stuck.ctx.reimbursementReturnedOpen(stuck.c);await assert.rejects(()=>stuck.ctx.reimbursementReturnedReadback(stuck.c),/APPROVAL_TASK_STILL_ACTIVE/);
 const instStuck=fixture('node508_instance_stuck');instStuck.c.prepared=await instStuck.ctx.reimbursementReturnedPrepare(instStuck.c);await instStuck.ctx.reimbursementReturnedOpen(instStuck.c);await assert.rejects(()=>instStuck.ctx.reimbursementReturnedReadback(instStuck.c),/WORKFLOW_INSTANCE_STILL_ACTIVE/);
 console.log('returned original: own rejected (-3/578) and unapproved applicant (-2/508) daily, close-workflow, queue readback passed');
})().catch(e=>{console.error(e);process.exitCode=1});
