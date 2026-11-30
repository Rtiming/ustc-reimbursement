const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),{webcrypto}=require('node:crypto');
const code=fs.readFileSync(require('node:path').join(__dirname,'../tools/finance_note_files_api.js'),'utf8');
const targetContext=vm.createContext({});vm.runInContext(code,targetContext);
const mirror={native_save:{original:{'t.SPEC_FILE':'OLD','t.preticket':'OLD'}},target:{'t.SPEC_FILE':'OLD|NEW','t.preticket':'OLD','untouched':'KEEP'}};
const mirrored=targetContext.reimbursementNoteFilesTarget(mirror);assert.equal(mirrored['t.preticket'],'OLD|NEW');assert.equal(mirrored.untouched,'KEEP');assert.equal(mirror.target['t.preticket'],'OLD');
mirror.native_save.original['t.preticket']='UNRELATED';assert.equal(targetContext.reimbursementNoteFilesTarget(mirror)['t.preticket'],'OLD');
async function fixture(){
 const bytes=new TextEncoder().encode('original supporting document'),sha=Buffer.from(await webcrypto.subtle.digest('SHA-256',bytes)).toString('hex');
 const meta={path:'/fixture/support.pdf',name:'support.pdf',size:bytes.length,sha256:sha};let uploads=0,saves=0,downloads=0,target;
 const original={'t.spec_response':'old','t.SPEC_FILE':'KEEP'},prepared={case_id:'case',serial:'100',bill:{'t.status':'-99','t.lc_finish':'F'},upload_policy:{filetypes:'*.pdf；*.jpg；'},original,scope:{xtype:'33&33'},definition_sha256:'fixed'};
 const ctx=vm.createContext({window:{},setTimeout:fn=>fn(),crypto:webcrypto,TextEncoder,Uint8Array,atob,File,FormData,AbortSignal,URL,URLSearchParams,location:{href:'https://cwzh.ustc.edu.cn/YBX/main.jsp'},
  createReimbursementHttp:(who,options)=>{assert.equal(options.timeout,15000);return{guard(){}}},
  reimbursementNotesBuild:async c=>({report:{...prepared,changes:{'t.spec_response':'new','t.SPEC_FILE':'KEEP|'+c.attachment_items[0].filecode+'&support.pdf&.pdf&WF_YBX'}}}),
  reimbursementNotesSave:async c=>{saves++;target={...c.expected_plan.original,...c.expected_plan.changes};return{ok:true,save_dispatched:true}},
  reimbursementNotesPrepare:async()=>({original:target||original,changes:{},bill:{'t.serial_no':'100'}}),
  fetch:async url=>{if(url.startsWith('fileSystem_save')){uploads++;return{ok:true,text:async()=>'A'.repeat(32)}}downloads++;return{ok:true,arrayBuffer:async()=>bytes.buffer}}});
 vm.runInContext(code,ctx);const c={case_id:'case',serial:'100',expected_userid:'TEST001',execute:true,pending_registered:true,token:'b'.repeat(64),source_files:[meta]};
 const run=extra=>vm.runInContext('reimbursementNoteFilesWrite('+JSON.stringify({...c,...extra})+')',ctx);
 const progress=()=>vm.runInContext('reimbursementNoteFilesProgress('+JSON.stringify(c)+')',ctx);
 await run({step:'start',prepared});
 assert.equal((await progress()).files[0].received,0);
 await assert.rejects(()=>run({step:'append',index:0,offset:0,base64:Buffer.from(bytes).toString('base64'),chunk_sha256:'0'.repeat(64)}));
 await run({step:'append',index:0,offset:0,base64:Buffer.from(bytes).toString('base64'),chunk_sha256:sha});
 await run({step:'upload',index:0});await assert.rejects(()=>run({step:'upload',index:0}));
 const staged=await progress();assert.equal(staged.files[0].verified,true);const readCount=downloads;await progress();assert.equal(downloads,readCount);assert.equal(uploads,1);assert.equal(saves,0);
 ctx.window.__ustcNoteFilesV1[c.token].files[0].phase='upload_requested';await assert.rejects(progress);
 const recover=extra=>vm.runInContext('reimbursementNoteFilesReuseVerified('+JSON.stringify({...c,existing_files:[{meta,filecode:'B'.repeat(32)}],...extra})+')',ctx);
 await assert.rejects(()=>recover({existing_files:[{meta:{...meta,sha256:'0'.repeat(64)},filecode:'B'.repeat(32)}]}));
 assert.equal(ctx.window.__ustcNoteFilesV1[c.token].files[0].phase,'upload_requested');
 const reused=await recover();assert.equal(reused.unresolved_uploads_preserved,1);assert.equal(uploads,1);assert.equal(saves,0);
 assert.equal(ctx.window.__ustcNoteFilesV1[c.token].files[0].filecode,'B'.repeat(32));
 target={...original,changed:'must refuse'};await assert.rejects(progress);target=undefined;
 const saved=await run({step:'save'});await assert.rejects(()=>run({step:'save'}));assert.equal(uploads,1);assert.equal(saves,1);
 await assert.rejects(progress);
 const downloadsBeforeIndependent=downloads;
 const read=await vm.runInContext('reimbursementNoteFilesRead('+JSON.stringify({...c,original_save:saved})+')',ctx);assert(read.ok);assert(read.files[0].verified);assert.equal(downloads,downloadsBeforeIndependent+1);assert(read.original['t.SPEC_FILE'].startsWith('KEEP|'));
 await assert.rejects(()=>run({step:'start',prepared}));
 const bad={...c,token:'c'.repeat(64),source_files:[{...meta,name:'support.docx'}],step:'start',prepared};
 await assert.rejects(()=>vm.runInContext('reimbursementNoteFilesWrite('+JSON.stringify(bad)+')',ctx));
}
fixture().then(()=>console.log('note files: source SHA, native type, single upload/save, retained references and byte readback passed')).catch(e=>{console.error(e);process.exitCode=1});
