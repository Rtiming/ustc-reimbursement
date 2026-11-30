/* 补充附件只绑定当前草稿33&33事项，原附件和其他字段保持原值。 */
async function reimbursementNoteFilesWrite(c){
  const key='__ustcNoteFilesV1',hash=async b=>[...new Uint8Array(await crypto.subtle.digest('SHA-256',b))].map(x=>x.toString(16).padStart(2,'0')).join('');
  if(!c.execute||!c.pending_registered||!/^[a-f0-9]{64}$/.test(c.token))throw Error('NOTE_FILES_INTENT');
  let registry=Object.getOwnPropertyDescriptor(window,key)?.value;
  if(!registry){registry=Object.create(null);Object.defineProperty(window,key,{value:registry});}
  const report=s=>({ok:true,action:'note-files-save',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,phase:s.phase,
    files:s.files.map(f=>({meta:f.meta,filecode:f.filecode||null,received:f.received,phase:f.phase})),save_dispatched:s.save_dispatched,
    target:s.target||null,native_save:s.native_save||null,business_transport:'native_http',system_write:s.files.some(f=>f.phase.startsWith('upload'))||s.save_dispatched});
  if(c.step==='start'||c.step==='reuse'){
    if(registry[c.token]||c.prepared.case_id!==c.case_id||c.prepared.serial!==c.serial||c.prepared.bill['t.status']!=='-99'||c.prepared.bill['t.lc_finish']!=='F')throw Error('NOTE_FILES_ORIGINAL');
    const allowed=c.prepared.upload_policy.filetypes.split(/[;；]/).map(s=>s.trim().replace(/^\*\./,'' ).toLowerCase());
    if(c.source_files.some(f=>!allowed.includes(f.name.split('.').at(-1).toLowerCase())))throw Error('NOTE_FILES_EXTENSION');
    const reuse=c.step==='reuse';
    if(reuse&&(!Array.isArray(c.existing_files)||JSON.stringify(c.existing_files.map(f=>f.meta))!==JSON.stringify(c.source_files)||c.existing_files.some(f=>!/^[a-fA-F0-9]{32}$/.test(f.filecode))))throw Error('NOTE_FILES_REUSE_BINDING');
    const s={userid:c.expected_userid,case_id:c.case_id,serial:c.serial,prepared:c.prepared,phase:reuse?'uploaded':'staging',save_dispatched:false,
      files:reuse?c.existing_files.map(f=>({...f,received:f.meta.size,phase:'upload_received'})):c.source_files.map(meta=>({meta,bytes:new Uint8Array(meta.size),received:0,phase:'staging'}))};registry[c.token]=s;return report(s);
  }
  const s=registry[c.token];
  if(!s||s.userid!==c.expected_userid||s.case_id!==c.case_id||s.serial!==c.serial||JSON.stringify(s.files.map(f=>f.meta))!==JSON.stringify(c.source_files))throw Error('NOTE_FILES_ORIGINAL_SESSION');
  if(c.step==='save'){
    if(s.save_dispatched||s.files.some(f=>f.phase!=='upload_received'))throw Error('NOTE_FILES_SAVE_ONCE');
    const items=s.files.map(f=>({meta:f.meta,filecode:f.filecode}));
    const built=await reimbursementNotesBuild({...c,attachment_items:items});
    for(const k of ['original','scope','definition_sha256'])if(JSON.stringify(built.report[k])!==JSON.stringify(s.prepared[k]))throw Error('NOTE_FILES_ORIGINAL_CHANGED:'+k);
    s.target={...built.report.original,...built.report.changes};s.save_dispatched=true;s.phase='save_requested';
    s.native_save=await reimbursementNotesSave({...c,attachment_items:items,expected_plan:built.report});
    s.phase=s.native_save.ok?'saved':'save_unconfirmed';
    return {...report(s),ok:s.native_save.ok,requires_independent_readback:true};
  }
  if(!Number.isSafeInteger(c.index)||c.index<0||c.index>=s.files.length)throw Error('NOTE_FILES_INDEX');
  const f=s.files[c.index];
  if(c.step==='append'){
    if(f.phase!=='staging'||c.offset!==f.received||typeof c.base64!=='string'||c.base64.length>174764)throw Error('NOTE_FILES_CHUNK');
    const bytes=Uint8Array.from(atob(c.base64),x=>x.charCodeAt(0));
    if(!bytes.length||bytes.length>131072||f.received+bytes.length>f.meta.size||await hash(bytes)!==c.chunk_sha256)throw Error('NOTE_FILES_CHUNK_SHA');
    f.bytes.set(bytes,f.received);f.received+=bytes.length;
    if(f.received===f.meta.size){if(await hash(f.bytes)!==f.meta.sha256)throw Error('NOTE_FILES_SOURCE_SHA');f.phase='staged';}
    return report(s);
  }
  if(c.step!=='upload'||f.phase!=='staged')throw Error('NOTE_FILES_UPLOAD_ONCE');
  const http=createReimbursementHttp(c.expected_userid,{prefix:'NOTE_FILES',requests:[],timeout:15000,allowed:['definition']});http.guard();
  const data=new FormData();data.append('doc',new File([f.bytes],f.meta.name));f.phase='upload_requested';
  const response=await fetch('fileSystem_saveAction.action?projid=WF_YBX&needBase64=false&needMd5=true&needTransPic=false',
    {method:'POST',credentials:'same-origin',redirect:'error',body:data,signal:AbortSignal.timeout(30000)});
  if(!response.ok)throw Error('NOTE_FILES_UPLOAD_HTTP:'+response.status);
  f.filecode=await response.text();http.guard();
  if(!/^[A-Fa-f0-9]{32}$/.test(f.filecode))throw Error('NOTE_FILES_FILECODE');
  f.phase='upload_received';delete f.bytes;return report(s);
}

// 仅接回明确撤销原单的同费用附件：先独立下载全部原句柄核SHA，
// 再替换本地未完成进度；未知上传回执仍留档，不重传也不作为附件关联。
async function reimbursementNoteFilesReuseVerified(c){
  const s=Object.getOwnPropertyDescriptor(window,'__ustcNoteFilesV1')?.value?.[c.token];
  if(!s||s.userid!==c.expected_userid||s.case_id!==c.case_id||s.serial!==c.serial||s.save_dispatched
     ||JSON.stringify(s.files.map(f=>f.meta))!==JSON.stringify(c.source_files)
     ||!Array.isArray(c.existing_files)||JSON.stringify(c.existing_files.map(f=>f.meta))!==JSON.stringify(c.source_files)
     ||c.existing_files.some(f=>!/^[A-Fa-f0-9]{32}$/.test(f.filecode))
     ||s.files.some(f=>!['staging','staged','upload_requested','upload_received'].includes(f.phase)))throw Error('NOTE_FILES_REUSE_ORIGINAL');
  const http=createReimbursementHttp(c.expected_userid,{prefix:'NOTE_FILES',requests:[],timeout:15000,allowed:['definition']});http.guard();
  const live=await reimbursementNotesPrepare(c);
  if(JSON.stringify(live.original)!==JSON.stringify(s.prepared.original))throw Error('NOTE_FILES_REUSE_ORIGINAL_CHANGED');
  const hash=async b=>[...new Uint8Array(await crypto.subtle.digest('SHA-256',b))].map(x=>x.toString(16).padStart(2,'0')).join('');
  const replacements=[];
  for(let i=0;i<s.files.length;i++){
    const old=s.files[i],chosen=old.phase==='upload_received'?old:c.existing_files[i];
    const url=new URL('fileSystem_getAction.action',location.href);url.search=new URLSearchParams({seq:chosen.filecode,minFile:'0',type:'.'+old.meta.name.split('.').at(-1),projid:'WF_YBX'});
    await new Promise(resolve=>setTimeout(resolve,1000));
    let response;
    try{response=await fetch(url.href,{credentials:'same-origin',redirect:'manual',signal:AbortSignal.timeout(30000)});}
    catch(error){throw Error('NOTE_FILES_REUSE_FETCH:'+i+':'+error.message);}
    if(!response.ok)throw Error('NOTE_FILES_REUSE_HTTP:'+i+':'+response.status+':'+response.type);
    const bytes=new Uint8Array(await response.arrayBuffer());
    http.guard();
    if(!response.ok||bytes.length!==old.meta.size||await hash(bytes)!==old.meta.sha256)throw Error('NOTE_FILES_REUSE_BYTES');
    replacements.push({...old,filecode:chosen.filecode,received:old.meta.size,phase:'upload_received',
      ...(old.phase==='upload_requested'?{unresolved_upload_preserved:true}:{}),bytes:undefined});
  }
  s.files=replacements;
  return {ok:true,complete:true,action:'note-files-reuse-verified',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,
    count:s.files.length,unresolved_uploads_preserved:s.files.filter(f=>f.unresolved_upload_preserved).length,
    save_dispatched:false,system_write:false,business_transport:'native_http'};
}

// 分批只读下载的成功SHA保留10分钟；失败只重读未完成项，不重放上传或保存。
async function reimbursementNoteFileVerifyBytes(f,cache){
  const key=f.filecode+':'+f.meta.sha256+':'+f.meta.size,prior=cache[key];
  if(prior?.verified===true&&Date.now()-Date.parse(prior.downloaded_at_utc)>=0&&Date.now()-Date.parse(prior.downloaded_at_utc)<600000)return prior;
  const url=new URL('fileSystem_getAction.action',location.href);url.search=new URLSearchParams({seq:f.filecode,minFile:'0',type:'.'+f.meta.name.split('.').at(-1),projid:'WF_YBX'});
  await new Promise(resolve=>setTimeout(resolve,1000));
  const response=await fetch(url.href,{credentials:'same-origin',redirect:'error',signal:AbortSignal.timeout(30000)}),bytes=new Uint8Array(await response.arrayBuffer());
  const sha=[...new Uint8Array(await crypto.subtle.digest('SHA-256',bytes))].map(n=>n.toString(16).padStart(2,'0')).join('');
  if(!response.ok||bytes.length!==f.meta.size||sha!==f.meta.sha256)throw Error('NOTE_FILES_DOWNLOADED_BYTES');
  return cache[key]={sha256:sha,verified:true,downloaded_at_utc:new Date().toISOString()};
}

async function reimbursementNoteFilesProgress(c){
  const s=Object.getOwnPropertyDescriptor(window,'__ustcNoteFilesV1')?.value?.[c.token];
  if(!s||s.userid!==c.expected_userid||s.case_id!==c.case_id||s.serial!==c.serial||s.save_dispatched||JSON.stringify(s.files.map(f=>f.meta))!==JSON.stringify(c.source_files)||s.files.some(f=>!['staging','staged','upload_received'].includes(f.phase)))throw Error('NOTE_FILES_RESUME_UNKNOWN_STATE');
  const live=await reimbursementNotesPrepare(c);
  if(JSON.stringify(live.original)!==JSON.stringify(s.prepared.original))throw Error('NOTE_FILES_RESUME_ORIGINAL_CHANGED');
  const hash=async b=>[...new Uint8Array(await crypto.subtle.digest('SHA-256',b))].map(x=>x.toString(16).padStart(2,'0')).join(''),files=[];
  for(const f of s.files){
    const item={meta:f.meta,phase:f.phase,received:f.received,filecode:f.filecode||null};
    if(f.phase==='upload_received'){
      Object.assign(item,await reimbursementNoteFileVerifyBytes(f,s.verified_downloads??=Object.create(null)));
    }else item.prefix_sha256=await hash(f.bytes.slice(0,f.received));
    files.push(item);
  }
  return {ok:true,complete:true,action:'note-files-progress',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,token:c.token,files,save_dispatched:false,system_write:false};
}

async function reimbursementNoteFilesUnapplied(c){
  const s=Object.getOwnPropertyDescriptor(window,'__ustcNoteFilesV1')?.value?.[c.token];
  if(!s||s.userid!==c.expected_userid||s.case_id!==c.case_id||s.serial!==c.serial||s.save_dispatched||s.files.some(f=>f.filecode||!['staging','staged'].includes(f.phase)))throw Error('NOTE_FILES_UNAPPLIED_STATE');
  const live=await reimbursementBusinessApi({...c,action:'bill-read',domain:'notes'}),row=live.sections.find(s=>s.funcno==='76')?.rows?.[0];
  if(!row||row.SPEC_FILE!==c.prepared.original['t.SPEC_FILE']||row.SPEC_RESPONSE!==c.prepared.original['t.spec_response'])throw Error('NOTE_FILES_UNAPPLIED_FIELDS');
  return {ok:true,complete:true,action:'note-files-unapplied',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,
    no_upload_dispatched:true,save_dispatched:false,system_write:false,business_transport:'native_http',bill:live.bill};
}

function reimbursementNoteFilesTarget(saved){
  const target={...saved.target},original=saved.native_save?.original;
  // Native F76 binds PRETICKET as the prior-file mirror of SPEC_FILE.
  // The server refreshes that mirror after a successful attachment save.
  if(original&&Object.hasOwn(original,'t.preticket')&&original['t.preticket']===original['t.SPEC_FILE']&&target['t.SPEC_FILE']!==original['t.SPEC_FILE'])target['t.preticket']=target['t.SPEC_FILE'];
  return target;
}
async function reimbursementNoteFilesRead(c){
  const saved=c.original_save;
  if(saved.case_id!==c.case_id||saved.serial!==c.serial||saved.expected_userid!==c.expected_userid||saved.save_dispatched!==true||!saved.target||JSON.stringify(saved.files.map(f=>f.meta))!==JSON.stringify(c.source_files))throw Error('NOTE_FILES_READ_BINDING');
  const live=await reimbursementNotesPrepare({...c,attachment_ref_repair:undefined,attachment_items:saved.files.map(f=>({meta:f.meta,filecode:f.filecode}))});
  const expectedTarget=reimbursementNoteFilesTarget(saved);
  const matchesTarget=JSON.stringify(live.original)===JSON.stringify(expectedTarget),matchesOriginal=JSON.stringify(live.original)===JSON.stringify(saved.native_save?.original);
  if(!matchesTarget&&!matchesOriginal)throw Error('NOTE_FILES_PERSISTED_FIELDS');
  const files=[];
  let registry=Object.getOwnPropertyDescriptor(window,'__ustcNoteFileReadsV1')?.value;
  if(!registry){registry=Object.create(null);Object.defineProperty(window,'__ustcNoteFileReadsV1',{value:registry});}
  const scope=JSON.stringify([c.case_id,c.serial,c.expected_userid,saved.files,expectedTarget]);
  const cache=(registry[scope]??=Object.create(null));
  for(const f of saved.files){
    files.push({meta:f.meta,filecode:f.filecode,...await reimbursementNoteFileVerifyBytes(f,cache)});
  }
  return {ok:files.every(f=>f.verified),complete:true,action:'note-files-readback',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,
    original:live.original,files,matches_target:matchesTarget,matches_original:matchesOriginal,business_transport:'native_http',system_write:false,save_dispatched:false,bill:live.bill};
}
