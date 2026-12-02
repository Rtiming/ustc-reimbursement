/* 总体说明只修改定稿正文；其他事项、附件、签字人与隐藏原字段全部保留。 */
async function reimbursementNotesBuild(c) {
  const requests = [], http = createReimbursementHttp(c.expected_userid, {prefix:'NOTES_API', requests,
    timeout:15000, allowed:['definition','button','procedure']});
  const xtype = c.notes_xtype || '33&33', xparts = xtype.split('&');
  // 特殊事项与总体说明共用W54/F76；只接受学校确认页列出的两段相同标识，附件仍只在33&33处理。
  if (xtype !== '33&33' && !(xparts.length===2 && /^[A-Za-z][A-Za-z0-9_]{1,60}$/.test(xparts[0]) && xparts[0]===xparts[1])) throw Error('NOTES_API_ITEM_SCOPE');
  if (xtype !== '33&33' && c.attachment_items) throw Error('NOTES_API_ITEM_ATTACHMENT_SCOPE');
  const notes = c.explanations;
  if (!notes || typeof notes.general !== 'string' || !Array.isArray(notes.card_notes || []) ||
      (notes.card_notes || []).some(row => typeof row.text !== 'string')) throw Error('NOTES_API_PARAMETERS');
  const text = [notes.general, ...(notes.card_notes || []).map(row => row.text)].join('\n\n');
  if (!text.trim() && notes.record_only !== true) throw Error('NOTES_API_EMPTY_TEXT');
  const contract = c.notes_contract;
  if (contract.xtype !== '33&33' || contract.winno !== '54' || contract.funcno !== '76') throw Error('NOTES_API_SCOPE');
  const native = await ReimbursementNativeForm.definition(http, contract);
  const {data:context,set,get} = http.contextCopy();
  set('61-serialno',c.serial);set('61-XTYPE',xtype);
  for (const key of contract.initialization_keys) set(key,'');
  const command = ReimbursementNativeProtocol.command('',native.win.beforeLoadProcs,context,native.form.typeMap);
  if(native.win.beforeLoadProcs.length!==1||!native.win.beforeLoadProcs[0].startsWith('`$58b694abd964e33c1568b2b7c762a9dc:'))throw Error('NOTES_API_INITIALIZATION_CHANGED');
  const raw = await http.post('common_callProc.action', {procName:native.win.beforeLoadProcs[0].split(':')[0].slice(1),projid:'WF_YBX',userData:JSON.stringify(context)},'text');
  const keys = [...raw.matchAll(/(?:local\(|;)([^():;]+):/g)].map(m=>m[1]);
  const allowed = new Set(contract.initialization_keys.map(k=>k.toUpperCase()));
  if (keys.some(k=>!allowed.has(k.toUpperCase()))) throw Error('NOTES_API_INITIALIZATION_CONTEXT:'+JSON.stringify(keys));
  ReimbursementNativeProtocol.applyResponse(raw,context,keys);
  const read = await reimbursementBusinessApi({...c, action:'bill-read', domain:'notes', notes_xtype:xtype});
  const rows = read.sections.find(s => s.funcno === '76')?.rows;
  if (rows?.length !== 1) throw Error('NOTES_API_BINDING_COUNT');
  if (rows[0].SPEC_TYPE!==xparts[0] || rows[0].SPEC_GUID!==xparts[1]) throw Error('NOTES_API_BOUND_SCOPE');
  // 学校先执行窗口初始化，再用绑定值填表；不让初始化默认值覆盖原说明或附件。
  const original = ReimbursementNativeForm.bind(native.form,rows[0],set);
  const changes = notes.record_only === true || original['t.spec_response'] === text ? {} : {'t.spec_response':text};
  if (c.attachment_items) {
    const field=native.form.formFields.find(f=>f.fieldname==='t.SPEC_FILE');
    if(field?.inputtype!=='uploadfile'||field.needTransPic!=='false'||field.includeMD5Code!=='true'||field.includebase64code!=='false')throw Error('NOTES_API_ATTACHMENT_DEFINITION');
    if(c.attachment_ref_repair&&original['t.SPEC_FILE']!==c.attachment_ref_repair.expected_original)throw Error('NOTES_API_ATTACHMENT_REPAIR_DRIFT');
    const parts=c.attachment_ref_repair?[]:original['t.SPEC_FILE']?original['t.SPEC_FILE'].split('|'):[];
    for(const item of c.attachment_items){
      if(!/^[A-Fa-f0-9]{32}$/.test(item.filecode)||!item.meta?.name||/[&|\r\n]/.test(item.meta.name))throw Error('NOTES_API_ATTACHMENT_REFERENCE');
      const value=item.filecode+'&'+item.meta.name+'&.'+item.meta.name.split('.').at(-1)+'&WF_YBX';
      const found=parts.filter(p=>p.split('&')[0]===item.filecode);
      if(found.length>1||found.length===1&&found[0]!==value)throw Error('NOTES_API_ATTACHMENT_CONFLICT');
      if(!found.length)parts.push(value);
    }
    if(parts.join('|')!==original['t.SPEC_FILE'])changes['t.SPEC_FILE']=parts.join('|');
  }
  for (const [key,value] of Object.entries(changes)) set('76-'+key,value);
  const visible = ReimbursementNativeForm.visible(native.form,get('61-spec_des'));
  const optionMode=get('61-SPEC_OPTIONS');
  if (['Y','A','X'].includes(optionMode)) visible.delete('t.spec_response');
  if (optionMode!=='Y') visible.delete('t.spec_response_select');
  if (optionMode!=='X') visible.delete('t.spec_response_xmselect');
  if (!get('61-spec_des').split(',').includes('0')) visible.delete('t.SPEC_FILE');
  ReimbursementNativeForm.validate(native.form,visible,get,Object.keys(changes));
  if (get('61-write_isnull')==='Y' && !get('76-t.spec_response').trim() ||
      get('61-upload_isnull')==='Y' && !get('76-t.SPEC_FILE').trim() ||
      get('61-option_isnotnull')==='Y' && !get('76-t.spec_response_select').trim() ||
      get('61-option_isnotnull')==='X' && !get('76-t.spec_response_xmselect').trim()) throw Error('NOTES_API_NATIVE_REQUIRED');
  const saveCommand = ReimbursementNativeProtocol.command(native.save.check_func,native.save.procs,context,native.form.typeMap);
  const report = {ok:true,complete:true,action:'notes-prepare',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,
    business_transport:'native_http',system_write:false,save_dispatched:false,page_context_modified:false,bill:read.bill,
    definition_sha256:native.hash,original,changes,visible_fields:[...visible],scope:{xtype,groups:get('61-spec_des'),option_mode:optionMode,record_only:notes.record_only===true},
    upload_policy:{filetypes:get('61-spec_filetype'),description:get('61-spec_filetype_ts'),size_limit:get('0-FJSC_FILESIZE'),model:get('61-upload_model')},
    initialization_context:Object.fromEntries(contract.initialization_keys.map(key=>[key,get(key)])),save_command:saveCommand,
    requests:[...read.requests,...requests],observed_at:new Date().toISOString()};
  return {report,http,requests,context,saveCommand,saveProcedure:native.save.procs};
}
async function reimbursementNotesPrepare(c) {return (await reimbursementNotesBuild(c)).report;}
async function reimbursementNotesSave(c) {
  let dispatched=false,prepared=null;
  try {
    if (c.execute!==true || !c.expected_plan) throw Error('NOTES_API_WRITE_INTENT');
    const built=await reimbursementNotesBuild(c);prepared=built.report;
    if (prepared.bill['t.status']!=='-99' || prepared.bill['t.lc_finish']!=='F') throw Error('NOTES_API_DRAFT_REQUIRED');
    for (const key of ['original','changes','scope','definition_sha256'])
      if (JSON.stringify(prepared[key])!==JSON.stringify(c.expected_plan[key])) throw Error('NOTES_API_PLAN_DRIFT:'+key);
    if (!Object.keys(prepared.changes).length) return {...prepared,action:'notes-save',state:'already_matches_readback_required',requires_readback:true};
    const procs=built.saveProcedure;
    if(procs?.length!==1||!procs[0].startsWith('`$c784c0ff6c5f38026555458522455704:'))throw Error('NOTES_API_SAVE_PROCEDURE_CHANGED');
    const saveContext={...built.context};
    saveContext['0-CURRWIN']='54';saveContext['0-CURRFUNC']='76';saveContext['0-CURRBTN']='保存';
    built.http.guard();dispatched=true;
    const raw=await built.http.post('common_callProc.action',{procName:procs[0].split(':')[0].slice(1),projid:'WF_YBX',userData:JSON.stringify(saveContext)},'text');
    if (!ReimbursementNativeProtocol.response(raw,[]).accepted) throw Error('NOTES_API_SAVE_REJECTED');
    return {...prepared,action:'notes-save',state:'saved_independent_readback_required',system_write:true,save_dispatched:true,requires_readback:true,native_response:raw};
  } catch (error) {
    return {ok:false,complete:false,action:'notes-save',case_id:c.case_id,serial:c.serial,expected_userid:c.expected_userid,
      business_transport:'native_http',system_write:dispatched,save_dispatched:dispatched,prepared,requires_readback:true,
      state:dispatched?'unknown_save_readback_required':'rejected_before_save',error:String(error.message)};
  }
}
