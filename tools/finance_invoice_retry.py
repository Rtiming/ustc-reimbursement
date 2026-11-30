#!/usr/bin/env python3
"""异常票据受控重试：先只读检查和预览，原生删除、确认及回读分别留证。"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from invoice_identity import source_identity, source_matches

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = 'ustc-finance-invoice-retry-v1'
PLAN_SCHEMA = 'ustc-finance-invoice-retry-plan-v1'
CONFIRM_ACTIONS = ('cleanup', 'reidentify', 'release')
PLAN_ACTIONS = ('refresh', *CONFIRM_ACTIONS)
BUTTON_KEYS = ['caption','captionTag','pre_compute','pre_check','call_proc','check_func','procs','post_check','acts','affects','jscontent','clickquery','clickqueryhint','autojump','btn_type','customFunc','hint']


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def load(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write('\n')


def text(value):
    return html.unescape(re.sub(r'<[^>]*>', '', str(value))).strip() if value is not None else ''


def validate_request(request):
    if not isinstance(request, dict) or not re.fullmatch(r'[A-Za-z0-9_-]+', str(request.get('case_id', ''))):
        raise ValueError('需要明确ASCII case_id')
    if not isinstance(request.get('tab_id'), str) or not re.fullmatch(r'[0-9]+', request['tab_id']):
        raise ValueError('需要实际ASCII tab_id字符串')
    if not isinstance(request.get('expected_userid'), str) or not request['expected_userid'].strip():
        raise ValueError('需要明确当前账号expected_userid')
    if str(request.get('grid', '')) not in ['53', '113']:
        raise ValueError('仅支持已观察原生53/113表格')
    for key in ('target_guids', 'target_filecodes'):
        values = request.get(key, [])
        if not isinstance(values, list) or len(values) > 20 or any(not isinstance(v, str) or not re.fullmatch(r'[A-Fa-f0-9]{32}', v) for v in values):
            raise ValueError('可选目标原生GUID/filecode须为最多20个32位十六进制字符串')
    return {**request, 'grid': str(request['grid'])}


def inspect_script(request, request_id=None):
    request = validate_request(request)
    if request_id is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', request_id):
        raise ValueError('request_id须为稳定ASCII标识')
    return r'''(()=>{
 const req=REQUEST,requestId=REQUEST_ID,vis=e=>!!e&&e.getClientRects().length>0;
 if(location.origin!=='https://cwzh.ustc.edu.cn'||$.getProjID()!=='WF_YBX')throw Error('财务主机或项目不符');
 const identity={userid:String($.UC.bindData('#0-userinfo.userid#')||''),username:String($.UC.bindData('#0-userinfo.username#')||'')};
 if(identity.userid!==req.expected_userid)throw Error('财务账号与本案不同');
 const grid=document.getElementById('gridWF_YBX_'+req.grid);
 if(!grid?.grid||!vis(grid))throw Error('指定原生表未加载或不可见');
 const q=$(grid),ids=q.jqGrid('getDataIDs'),rows=ids.map(id=>q.jqGrid('getRowData',id));
 const records=q.jqGrid('getGridParam','records'),loading=!!grid.grid.hDiv.loading;
 const selected=q.jqGrid('getGridParam','selarrrow'),selectedIds=Array.isArray(selected)?selected.map(String):null;
 const winno=req.grid==='113'?'79':'39',footSelector='.foot_winWF_YBX_'+winno+' button[btnname]',headSelector='#winWF_YBX_'+winno+'_head button[btnname]';
 const relevant=caption=>/删除|识别|认证|标注|处理|刷新/.test(String(caption||''));
 const captureErrors=[];
 const bounded=(value,path,max=12000)=>{if(value===undefined)return null;const s=typeof value==='function'?String(value):value;const encoded=JSON.stringify(s);if(encoded&&encoded.length>max){captureErrors.push({path,reason:'definition_string_budget'});return null;}return s;};
 const control=(e,selector)=>({tag:e.tagName,id:e.id,btnname:e.getAttribute('btnname'),text:e.innerText.trim(),visible:vis(e),disabled:!!e.disabled,selector,winno,onclick:bounded(e.getAttribute('onclick'),'control.onclick'),title:e.getAttribute('title'),href:e.getAttribute('href'),className:e.className||''});
 const pagerSelector='#gbox_gridWF_YBX_'+req.grid+' .ui-pg-button';
 const pagerNodes=[...document.querySelectorAll(pagerSelector)].filter(e=>relevant(e.getAttribute('title')||e.innerText));
 const controlNodes=[...new Set([...document.querySelectorAll(footSelector),...document.querySelectorAll(headSelector)])].filter(e=>relevant(e.getAttribute('btnname')||e.getAttribute('title')||e.innerText));
 if(controlNodes.length>50)captureErrors.push({path:'controls',reason:'control_count_budget'});
 const controls=controlNodes.slice(0,50).map(e=>control(e,e.closest?.('#winWF_YBX_'+winno+'_head')?headSelector:footSelector));
 if(pagerNodes.length>10)captureErrors.push({path:'pagerControls',reason:'control_count_budget'});
 const pagerControls=pagerNodes.slice(0,10).map(e=>{const item=control(e,pagerSelector),events=typeof $._data==='function'?$._data(e,'events'):null;
  const clicks=events?.click||[];if(clicks.length>5)captureErrors.push({path:'pagerControls.click','reason':'event_count_budget'});
  item.nativeClickHandlers=clicks.slice(0,5).map(x=>typeof x.handler==='function'?bounded(x.handler,'pagerControls.click'):null);return item;});
 const refreshNodes=[...document.querySelectorAll('[title],[btnname]')].filter(e=>vis(e)&&/刷新/.test(e.getAttribute('title')||e.getAttribute('btnname')||''));
 if(refreshNodes.length>20)captureErrors.push({path:'refreshControls',reason:'control_count_budget'});
 const refreshControls=refreshNodes.slice(0,20).map(e=>{const item=control(e,null);item.ancestorIds=[];let parent=e.parentElement;
  for(let n=0;parent&&n<6;n++,parent=parent.parentElement)if(parent.id)item.ancestorIds.push(parent.id);
  const events=typeof $._data==='function'?$._data(e,'events'):null;item.nativeClickHandlers=(events?.click||[]).slice(0,5).map(x=>typeof x.handler==='function'?bounded(x.handler,'refreshControls.click'):null);return item;});
 const windowNode=document.getElementById('winWF_YBX_'+winno)||grid.closest?.('.win')||grid.parentElement;
 const labelNodes=[...(windowNode?.querySelectorAll('a,button,span,div')||[])].filter(e=>vis(e)&&String(e.innerText||e.textContent||'').trim()==='刷新'&&![...e.children].some(c=>String(c.innerText||c.textContent||'').trim()==='刷新'));
 if(labelNodes.length>20)captureErrors.push({path:'refreshTextControls',reason:'control_count_budget'});
 const refreshTextControls=labelNodes.slice(0,20).map(e=>{const item=control(e,null);item.ancestorIds=[];let parent=e.parentElement;
  for(let n=0;parent&&n<8;n++,parent=parent.parentElement)if(parent.id)item.ancestorIds.push(parent.id);
  item.nativeNodes=[e,e.parentElement,e.parentElement?.parentElement].filter(Boolean).map((node,index)=>{const events=typeof $._data==='function'?$._data(node,'events'):null;
   return{level:index,tag:node.tagName,id:node.id||'',className:node.className||'',onclick:bounded(node.getAttribute('onclick'),'refreshText.onclick'),outerHTML:bounded(node.outerHTML,'refreshText.outerHTML',6000),nativeClickHandlers:(events?.click||[]).slice(0,5).map(x=>typeof x.handler==='function'?bounded(x.handler,'refreshText.click'):null)};});return item;});
 const defs=[],keys=['caption','captionTag','pre_compute','pre_check','call_proc','check_func','procs','post_check','acts','affects','jscontent','clickquery','clickqueryhint','autojump','btn_type','customFunc','hint'];
 for(const [key,page] of Object.entries($.page?.list||{}).slice(0,50)){
  for(const win of (Array.isArray(page?.wins)?page.wins:[]).slice(0,50)){
   if(String(win.winno)!==winno)continue;
   for(const button of (Array.isArray(win.func_btns)?win.func_btns:[]).slice(0,50)){
    if(!relevant(button.caption))continue;
    const value={pageKey:key,winno:String(win.winno)};
    for(const field of keys){
     const native=button[field];if(native===undefined)continue;
     const serial=typeof native==='function'?String(native):native;
     const encoded=JSON.stringify(serial);
     if(encoded&&encoded.length>12000){captureErrors.push({path:key+'.'+winno+'.'+field,reason:'definition_string_budget'});continue;}
     if(serial===null||['string','number','boolean'].includes(typeof serial)||Array.isArray(serial)&&serial.length<=30&&serial.every(x=>typeof x==='string'))value[field]=serial;
     else captureErrors.push({path:key+'.'+winno+'.'+field,reason:'unsupported_definition_type'});
    }
    defs.push(value);
   }
  }
 }
 const field=(row,key)=>row['t.'+key]??row[key]??'';
 const explicitTargets=(req.target_guids||[]).length+(req.target_filecodes||[]).length>0;
 const targetRows=ids.map((id,index)=>({id:String(id),row:rows[index]})).filter(x=>explicitTargets?
   (req.target_guids||[]).includes(String(field(x.row,'tk_guid')))||(req.target_filecodes||[]).includes(String(field(x.row,'filesequcode'))):
   req.grid==='113'||String(field(x.row,'tk_mod_flag'))!=='NORMAL');
 if(targetRows.length>20)captureErrors.push({path:'rowActionControls',reason:'target_row_count_budget'});
 const rowActionControls=targetRows.slice(0,20).map(x=>{
  const native=document.getElementById(x.id),nodes=[...(native?.querySelectorAll('a,button,[onclick]')||[])];
  if(nodes.length>20)captureErrors.push({path:'rowActionControls.'+x.id,reason:'row_control_count_budget'});
  return{rowId:x.id,native_guid:field(x.row,'tk_guid'),filecode:field(x.row,'filesequcode'),controls:nodes.slice(0,20).map(e=>control(e,null))};
 });
 const publicFunctions={};
 for(const name of ['reidentification','invoiceHandle','invoiceHandle_before','init_invoice_processing','ybx_jbxx_next_before']){
  const fn=window[name];publicFunctions[name]={available:typeof fn==='function',source:typeof fn==='function'?bounded(fn,'publicFunctions.'+name):null};
 }
 const selectionCallbacks={};
 for(const name of ['onSelectRow','onSelectAll']){const fn=q.jqGrid('getGridParam',name);selectionCallbacks[name]=typeof fn==='function'?bounded(fn,'selectionCallbacks.'+name):null;}
 const dialogs=[...document.querySelectorAll('.ui-dialog')].filter(vis).map((e,index)=>({index,id:e.id,text:e.innerText.trim(),buttons:[...e.querySelectorAll('button')].filter(vis).map(b=>({text:b.innerText.trim(),disabled:!!b.disabled,id:b.id}))}));
 const marker=requestId?(window.__ustcInvoiceRetry||{})[requestId]||null:null;
 const context={serial:textContext('#61-serialno#'),selected:String($.UC.bindData('#'+req.grid+'-multirows#')||''),currentFunc:textContext('#0-CURRFUNC#'),
  selected_filecode:textContext('#'+req.grid+'-t.filesequcode#'),selected_guid:textContext('#'+req.grid+'-t.tk_guid#'),selected_file_reference:textContext('#'+req.grid+'-t.tk_filecode#')};
 function textContext(k){return String($.UC.bindData(k)||'').trim();}
 return{ok:true,schema:'ustc-finance-invoice-retry-inspect-v1',observedAt:new Date().toISOString(),projid:'WF_YBX',identity,currentPage:String($.page.currPage),context,
   grid:{funcno:req.grid,records,rows,rowIds:ids.map(String),selectedRowIds:selectedIds,selectedRowId:q.jqGrid('getGridParam','selrow'),loading,complete:!loading&&records===rows.length,
    currentPage:q.jqGrid('getGridParam','page'),lastPage:q.jqGrid('getGridParam','lastpage'),pageSize:q.jqGrid('getGridParam','rowNum'),scope:'当前渲染页；未刷新或翻页，不推定覆盖全部记录'},
   controls,pagerControls,refreshControls,refreshTextControls,buttonDefinitions:defs,rowActionControls,publicFunctions,selectionCallbacks,definitionCaptureComplete:captureErrors.length===0,captureErrors,dialogs,marker,request_id:requestId,
   system_write:false,selection_write:false,deleted:false};
})()'''.replace('REQUEST_ID', json.dumps(request_id)).replace('REQUEST', json.dumps(request, ensure_ascii=False))


def body(receipt):
    for _ in range(4):
        if isinstance(receipt, dict) and receipt.get('ok') is True and ('grid' in receipt or 'action' in receipt):
            return receipt
        receipt = receipt.get('result') if isinstance(receipt, dict) else None
    raise ValueError('需要成功的原生检查/动作回执，未知结果不能放行')


def native_field(row, key):
    return row.get('t.' + key, row.get(key))


def registered_release_authorization(case_path):
    case_path = Path(case_path).resolve()
    registered = load(case_path).get('material_context', {}).get('pool_release_authorization')
    if not isinstance(registered, dict) or not isinstance(registered.get('path'), str):
        raise ValueError('本案未登记pool_release_authorization')
    path = (case_path.parent / registered['path']).resolve()
    if not path.is_relative_to(case_path.parent) or path.suffix.lower() != '.json':
        raise ValueError('授权文件须在来源案件私有目录内')
    return {'path': str(path), 'sha256': registered.get('sha256')}


def release_amount(value):
    plain = text(value)
    if not re.fullmatch(r'-?[0-9]+(?:\.[0-9]{1,2})?', plain):
        raise ValueError('票面金额须为精确到分的十进制金额')
    return Decimal(plain)


def release_authorization(request, at):
    ref = request.get('pool_release_authorization')
    if not isinstance(ref, dict) or not isinstance(ref.get('path'), str) or sha(ref['path']) != ref.get('sha256'):
        raise ValueError('本案释放授权缺失或SHA不符')
    authorization = load(ref['path'])
    who = request['expected_userid']
    if authorization.get('case_id') != request['case_id'] or authorization.get('expected_userid') != who:
        raise ValueError('释放授权与来源案件或账号不符')
    dest = authorization.get('destination') or {}
    if (authorization.get('reason') != 'cross_account_transfer'
            or not re.fullmatch(r'[A-Za-z0-9_-]+', str(dest.get('case_id', '')))
            or dest['case_id'] == request['case_id']
            or not re.fullmatch(r'[A-Za-z0-9]{2,40}', str(dest.get('userid', '')))
            or dest['userid'].casefold() == who.casefold()):
        raise ValueError('释放授权须登记不同案件及不同账号的跨账号去向')
    if any(not isinstance(authorization.get(key), str) or not authorization[key].strip() for key in ('owner_quote', 'source_ref')):
        raise ValueError('释放授权须登记本人原话及出处')
    authorized_at = parse_observed_time(authorization.get('authorized_at'))
    expires = parse_observed_time(authorization.get('expires_at'))
    if (authorized_at.utcoffset() != timedelta(0) or expires.utcoffset() != timedelta(0)
            or not authorized_at <= at < expires <= authorized_at + timedelta(hours=72)):
        raise ValueError('释放授权尚未生效、已过期或超出72小时')
    invoices = authorization.get('invoices')
    if not isinstance(invoices, list) or not 1 <= len(invoices) <= 20:
        raise ValueError('授权须精确列出1至20张票')
    entries = {}
    for item in invoices:
        number = item.get('invoice_number')
        identity = source_identity({'invoice_number_candidates': [number], 'invoice_code': item.get('invoice_code')}, True)
        source_sha = item.get('source_sha256')
        if not isinstance(source_sha, str) or not re.fullmatch(r'[a-f0-9]{64}', source_sha) or identity in entries:
            raise ValueError('授权票号或原件SHA无效或重复')
        entries[identity] = (source_sha, release_amount(item.get('amount')))
    if len({entry[0] for entry in entries.values()}) != len(entries):
        raise ValueError('授权原件SHA不能重复')
    return authorization, entries, expires


def require_live_release_authorization(plan, case_path):
    request = plan['request']
    mode = load(case_path).get('material_context', {}).get('execution_mode') or {}
    if sys.platform == 'darwin' and mode.get('mode') == 'full_control':
        raise ValueError('本人票池释放要求本案采用静默模式')
    if registered_release_authorization(case_path) != request.get('pool_release_authorization'):
        raise ValueError('本案登记的释放授权已改变或撤回')
    authorization, _, _ = release_authorization(request, datetime.now(timezone.utc))
    return authorization


def foreground_sample():
    if sys.platform == 'win32':
        from windows_edge_bridge import request
        observed = request('inventory').get('host_foreground')
        if not isinstance(observed, dict) or any(type(observed.get(k)) is not int or observed[k] <= 0 for k in ('hwnd', 'pid')):
            raise ValueError('Windows Native Messaging主机未回传有效前台窗口和进程号')
        return {'source': 'native_messaging_host', 'hwnd': observed['hwnd'], 'pid': observed['pid']}
    result = subprocess.run(['/usr/bin/lsappinfo', 'front'], check=True,
                            capture_output=True, text=True, timeout=5).stdout.strip()
    if not result:
        raise ValueError('lsappinfo未取得前台应用')
    return {'source': 'lsappinfo front', 'front': result}


def phase_timing(started, monotonic_start, stage):
    return {'started_at_utc': started.isoformat(),
            'finished_at_utc': datetime.now(timezone.utc).isoformat(),
            'total_seconds': round(time.monotonic() - monotonic_start, 3),
            'stage': stage, 'server_wait_seconds': 0.0}


def elapsed_receipt(receipt):
    if not isinstance(receipt.get('created_at_utc'), str) or not isinstance(receipt.get('executed_at_utc'), str):
        return None
    return max(0.0, (parse_observed_time(receipt['executed_at_utc']) - parse_observed_time(receipt['created_at_utc'])).total_seconds())


def release_timing(confirmed, readback_clock, pool, recognition):
    timings = confirmed.get('timing') or {}
    stages = dict.fromkeys(('inspect', 'preview', 'release', 'confirm', 'readback'))
    stages.update(timings.get('stages_seconds', {}))
    readback_seconds = [elapsed_receipt(pool), elapsed_receipt(recognition), readback_clock['total_seconds']]
    if None not in readback_seconds:
        stages['readback'] = round(sum(readback_seconds), 3)
    started = timings.get('sequence_started_at_utc')
    finished = readback_clock['finished_at_utc']
    return {**readback_clock, 'started_at_utc': started, 'finished_at_utc': finished,
            'total_seconds': round((parse_observed_time(finished) - parse_observed_time(started)).total_seconds(), 3) if started else None,
            'stages_seconds': stages,
            'tool_seconds': round(sum(stages.values()), 3) if None not in stages.values() else None}


def require_release_page(observed, target_guids=None):
    page = observed.get('release_page') or {}
    selected = page.get('selected_guids')
    if (page.get('clear') is not True or target_guids is not None
            and (not isinstance(selected, list) or any(guid not in target_guids for guid in selected))):
        raise ValueError('当前有报销单上下文、未处理弹框、未知勾选或目标外勾选；保留现场')


def release_inventory(pool_rows, recognition_rows):
    inventories = {}
    for grid, key, rows in [('53', 'tk_guid', pool_rows), ('113', 'tk_filecode', recognition_rows)]:
        entries = {}
        for row in rows:
            value = native_field(row, key)
            if not isinstance(value, str) or not value or value in entries:
                raise ValueError(f'完整{grid}库存的原生标识缺失或重复')
            entries[value] = digest(row)
        inventories[grid] = entries
    return inventories


def preview(request, manifest, pool_receipt, recognition_receipt, inspection, *, release_now=None):
    if request.get('action') != 'release':
        return _preview(request, manifest, pool_receipt, recognition_receipt, inspection)
    try:
        return _preview(request, manifest, pool_receipt, recognition_receipt, inspection,
                        release_now=release_now or datetime.now(timezone.utc))
    except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
        return {'schema': PLAN_SCHEMA, 'case_id': request.get('case_id'), 'action': 'release',
                'request': request, 'ready': False, 'readiness_reasons': [str(error)],
                'executed': False, 'system_write': False, 'selection_write': False}


def _preview(request, manifest, pool_receipt, recognition_receipt, inspection, *, release_now=None):
    from finance_invoice_reconcile import grid_scope, validate_sources
    from finance_surface import parse_recognition_error
    request = validate_request(request)
    native = body(inspection).get('business_transport') == 'native_http'
    action, grid = request.get('action'), request['grid']
    if action not in PLAN_ACTIONS:
        raise ValueError('预览action只支持refresh/reidentify/cleanup/release')
    release = action == 'release'
    if release and (grid != '53' or not native):
        raise ValueError('正常票释放仅支持53表固定HTTP入口')
    if manifest.get('case_id') != request['case_id'] or manifest.get('expected_userid') != request['expected_userid']:
        raise ValueError('候选manifest必须同案同账号')
    sources = {source_identity(s, True): s for s in validate_sources(manifest, True, allow_medical=True)}
    _, pool, ps = grid_scope(pool_receipt, '53', request['expected_userid'])
    _, recognition, rs = grid_scope(recognition_receipt, '113', request['expected_userid'])
    if not ps['complete'] or not rs['complete']:
        raise ValueError('预览须有完整票池和识别明细基线')
    observed = body(inspection)
    if observed.get('schema') != 'ustc-finance-invoice-retry-inspect-v1' or observed.get('identity', {}).get('userid') != request['expected_userid'] or observed.get('projid') != 'WF_YBX':
        raise ValueError('检查回执账号或原生范围不符')
    if str(observed.get('grid', {}).get('funcno')) != grid or observed['grid'].get('loading') is not False:
        raise ValueError('指定表检查未完成加载')
    if observed.get('definitionCaptureComplete') is not True or not native and (observed.get('dialogs') or observed.get('context', {}).get('serial')):
        raise ValueError('定义不完整、有未处理弹框或当前有报销单上下文')
    supplied = request.get('targets', [])
    if not isinstance(supplied, list) or len(supplied) > 20 or (action == 'refresh') != (len(supplied) == 0):
        raise ValueError('刷新不带票据目标，其他动作须明确1至20个目标')
    if action == 'reidentify' and (grid != '113' or len(supplied) != 1):
        raise ValueError('原生重识别仅支持113单票操作')
    full_rows = pool['rows'] if grid == '53' else recognition['rows']
    if observed['grid'].get('records') != len(full_rows):
        raise ValueError('当前记录数与完整基线不同，须更新完整回执')
    release_fields = {}
    if release:
        _, authorized, expires = release_authorization(request, release_now)
        supplied_identities = [source_identity({'invoice_number_candidates': [item.get('invoice_number')],
                                                 'invoice_code': item.get('invoice_code')}, True) for item in supplied]
        if len(supplied_identities) != len(authorized) or set(supplied_identities) != set(authorized):
            raise ValueError('释放目标集合须与授权完全一致')
        require_release_page(observed, [item.get('native_guid') for item in supplied])
        contract = load(ROOT/'data/finance_retry_contract.json')['grids']['53']
        if observed.get('definition_sha256') != contract['definition_sha256'] or observed.get('buttonDefinitions') != [contract['cleanup_button']]:
            raise ValueError('53原生批量删除定义与固定合同不符')
        if len(observed.get('grids', [])) != 2:
            raise ValueError('释放检查须取得完整双库存')
        for number, old in [('53', pool), ('113', recognition)]:
            _, current_grid, current_scope = grid_scope(inspection, number, request['expected_userid'])
            if not current_scope['complete'] or sorted(map(digest, current_grid['rows'])) != sorted(map(digest, old['rows'])):
                raise ValueError(f'完整{number}基线与当前检查不符')
        release_fields = {
            'authorization_checked_at_utc': release_now.isoformat(),
            'authorization_expires_at_utc': expires.isoformat(),
            'release_baseline': release_inventory(pool['rows'], recognition['rows']),
        }
    targets, used = [], set()
    for item in supplied:
        number, source_sha = item.get('invoice_number'), item.get('source_sha256')
        identity = source_identity({'invoice_number_candidates': [number], 'invoice_code': item.get('invoice_code')}, True)
        source = sources.get(identity)
        if source is None or source['sha256'] != source_sha or source_sha in used:
            raise ValueError('目标票号/SHA不是本案唯一原件')
        used.add(source_sha)
        key = 'tk_guid' if grid == '53' else 'filesequcode'
        value = item.get('native_guid' if grid == '53' else 'filecode')
        if not isinstance(value, str) or not re.fullmatch(r'[A-Fa-f0-9]{32}', value):
            raise ValueError('目标须有准确原生GUID/filecode')
        matches = [r for r in full_rows if native_field(r, key) == value]
        current = [r for r in observed['grid']['rows'] if native_field(r, key) == value]
        if len(matches) != 1 or len(current) != 1 or matches[0] != current[0]:
            raise ValueError('目标未唯一出现在当前页或与完整基线不同')
        row = matches[0]
        if release:
            if [r for r in full_rows if source_matches(r, source)] != [row]:
                raise ValueError(f'{number}：目标票号与完整票池原生行未唯一对应')
            if native_field(row, 'tk_mod_flag') != 'NORMAL' or native_field(row, 'auth_rst_desc') != '正常(已认证)':
                raise ValueError(f'{number}：仅释放正常已认证的发票')
            if text(native_field(row, 'serial_no')) or text(native_field(row, 'PC_Has_chosen')) not in ('', 'N', '0'):
                raise ValueError(f'{number}：已绑定单据或已选')
            expected_sha, expected_amount = authorized[identity]
            if (source_sha != expected_sha or release_amount(native_field(row, 'tk_total_amt')) != expected_amount
                    or source.get('total_amount') is not None and release_amount(source['total_amount']) != expected_amount):
                raise ValueError(f'{number}：原件SHA或票面金额与授权不符')
            error = None
            scope = '仅从当前账号票池移出所列正常票；保留原件和其他账号，目标账号上传另行办理'
        elif grid == '53':
            if action != 'cleanup' or not source_matches(row, source):
                raise ValueError('53仅支持明确票号异常记录清理')
            flag = text(native_field(row, 'tk_mod_flag'))
            if flag not in ('ERROR', 'ABNORMAL', 'FAILED', 'INVALID', 'EXCEPTION') or text(native_field(row, 'serial_no')) or text(native_field(row, 'PC_Has_chosen')) not in ('', 'N', '0'):
                raise ValueError('正常、已选、已绑定单据或非明确异常票不得清理')
            error = None
            scope = '仅删除当前账号该异常票池记录；不删除原件，不自动重传'
        else:
            if action == 'reidentify' and any(source_matches(r, source) for r in pool['rows']):
                raise ValueError('同票号已存在完整票池，应先归账核对，不能再次重识别')
            filename = native_field(row, 'show_filename')
            upload_binding=None
            if filename != source_sha + '.pdf':
                if native:
                    from finance_native_upload import validate_error_binding
                    bindings=[b for b in manifest.get('native_upload_bindings',[])if b.get('source_sha256')==source_sha
                        and b.get('invoice_number')==number and str(b.get('filecode','')).lower()==value.lower() and b.get('filename')==filename]
                    if len(bindings)==1:upload_binding=validate_error_binding(bindings[0],request['case_id'],request['expected_userid'])
                if upload_binding is None:raise ValueError('113目标须有SHA文件名或原HTTP上传ACK/filecode精确绑定')
            error = parse_recognition_error(native_field(row, 'show_err_msg'))
            if action == 'reidentify' and error['error_type'] == 'duplicate_reserved_invoice':
                raise ValueError('预约占用票不能按普通重识别反复尝试')
            if action == 'cleanup' and not error['display_text']:
                raise ValueError('无错待识别先刷新或单票重识别，不直接当失败记录清理')
            scope = ('仅删除本账号失败上传队列记录；预约仍受阻，不释放他人预约'
                     if error['error_type'] == 'duplicate_reserved_invoice' else '仅处理本账号识别记录，不修改原始票据或他人预约')
        binding_fields=({'native_filename':filename, **({'native_upload_binding':upload_binding}if upload_binding else{})} if native and grid=='113' else {})
        targets.append({'invoice_number': number, **({'invoice_code': identity[1]} if identity[0] == 'medical' else {}),
            'source_sha256': source_sha, 'source_path': source['path'],
            'native_key': key, 'native_value': value, 'native_row': row, **binding_fields, 'recognition_error': error, 'cleanup_scope': scope})
    selected = observed['grid'].get('selectedRowIds')
    if not native and not isinstance(selected, list):
        raise ValueError('未取得真实原生勾选集合')
    if not native and action != 'refresh':
        visible_ids = observed['grid'].get('rowIds')
        if not isinstance(visible_ids, list) or len(visible_ids) != len(observed['grid']['rows']):
            raise ValueError('未取得与当前行一一对应的原生行ID')
        target_ids = {str(row_id) for row_id, row in zip(visible_ids, observed['grid']['rows'])
                      if any(native_field(row, target['native_key']) == target['native_value'] for target in targets)}
        if set(map(str, selected)) - target_ids:
            raise ValueError('存在本次目标以外的原生勾选，保留用户现场并停止')
    caption = '重新识别' if action == 'reidentify' else '批量删除'
    definitions = [d for d in observed.get('buttonDefinitions', []) if d.get('caption') == caption]
    controls = [c for c in observed.get('controls', []) if c.get('btnname') == caption and c.get('visible') is True and c.get('disabled') is False]
    reasons, definition, refresh_control = [], None, None
    if native:
        if action == 'reidentify' and observed.get('native_ocr_contract_verified') is not True:
            reasons.append('原生OCR固定回调合同未完整核实')
        if action != 'refresh' and len(definitions) != 1:
            reasons.append('HTTP清理定义不唯一')
        definition = definitions[0] if len(definitions) == 1 else None
    elif action == 'refresh':
        refreshes = [n for c in observed.get('refreshTextControls', []) if c.get('visible') is True and c.get('text') == '刷新'
                     for n in c.get('nativeNodes', []) if n.get('id') == 'gridWF_YBX_113_refresh' and n.get('tag') == 'DIV'
                     and len(n.get('nativeClickHandlers', [])) == 1 and 'reloadGrid' in n['nativeClickHandlers'][0]]
        if grid != '113' or len(refreshes) != 1:
            reasons.append('未捕获唯一113原生刷新控件及reloadGrid监听器')
        else:
            refresh_control = refreshes[0]
    elif len(definitions) != 1 or len(controls) != 1:
        reasons.append('原生动作定义或可见按钮不唯一')
    else:
        definition = definitions[0]
        if action == 'cleanup' and (definition.get('clickquery') is not True or not definition.get('clickqueryhint')):
            reasons.append('删除入口没有明确原生确认步骤')
        if action == 'reidentify' and (definition.get('pre_check') is not True or not definition.get('check_func') or definition.get('clickquery') is not False):
            reasons.append('重识别原生守卫或确认合同改变')
    return {**release_fields, **({'business_transport':'native_http'} if native else {}), 'schema': PLAN_SCHEMA, 'case_id': request['case_id'], 'action': action, 'request': request,
        'ready': not reasons, 'readiness_reasons': reasons, 'targets': targets, 'before_selected_row_ids': selected,
        'button_definition': definition, 'refresh_control': refresh_control,
        'selection_callbacks': observed.get('selectionCallbacks'),
        'scope': {'complete_pool': ps, 'complete_recognition': rs, 'visible_page': observed['grid'].get('currentPage'),
            'visible_row_count': len(observed['grid']['rows']), 'grid_records': len(full_rows)},
        'executed': False, 'system_write': False, 'selection_write': False,
        'protected_native_ids': [native_field(row, 'tk_guid' if grid == '53' else 'filesequcode') for row in full_rows
                                 if native_field(row, 'tk_guid' if grid == '53' else 'filesequcode') not in {t['native_value'] for t in targets}]}


def validate_plan(plan, expected_action=None):
    if not isinstance(plan, dict) or plan.get('schema') != PLAN_SCHEMA or plan.get('case_id') != plan.get('request', {}).get('case_id'):
        raise ValueError('须为同案正式异常处理预览计划')
    validate_request(plan['request'])
    if plan.get('action') not in PLAN_ACTIONS or plan['action'] != plan['request'].get('action'):
        raise ValueError('计划动作与请求不同')
    if plan['action'] == 'release' and (plan.get('business_transport') != 'native_http' or plan['request']['grid'] != '53'):
        raise ValueError('正常票释放仅支持53表固定HTTP入口')
    if expected_action and plan['action'] != expected_action:
        raise ValueError('执行动作与已预览计划不同')
    if plan.get('ready') is not True:
        raise ValueError('预览尚未就绪：' + '; '.join(plan.get('readiness_reasons', [])))
    return plan


def verify_plan_evidence(plan):
    evidence = plan.get('inputs_evidence')
    if not isinstance(evidence, dict) or not {'request', 'manifest', 'pool', 'recognition', 'inspection'}.issubset(evidence):
        raise ValueError('计划须绑定全部输入文件SHA')
    for item in evidence.values():
        if not isinstance(item, dict) or sha(item['path']) != item.get('sha256'):
            raise ValueError('预览输入证据已变化，须重新预览')
    for target in plan['targets']:
        if target.get('native_upload_binding'):
            from finance_native_upload import validate_error_binding
            validate_error_binding(target['native_upload_binding'],plan['case_id'],plan['request']['expected_userid'])
        if sha(target['source_path']) != target['source_sha256']:
            raise ValueError('目标原件SHA已变化')
    release_now = parse_observed_time(plan['authorization_checked_at_utc']) if plan['action'] == 'release' else None
    rebuilt = preview(*(load(evidence[k]['path']) for k in ('request', 'manifest', 'pool', 'recognition', 'inspection')),
                      release_now=release_now)
    if {k: v for k, v in plan.items() if k not in {'inputs_evidence', 'timing'}} != rebuilt:
        raise ValueError('计划内容与冻结输入重建结果不同')


def validate_confirm_evidence(plan, receipt, inspection):
    validate_plan(plan)
    if plan.get('business_transport')=='native_http':
        from finance_native_retry import confirm_evidence
        return confirm_evidence(plan,receipt,inspection)
    if plan['action'] not in ('cleanup', 'reidentify'):
        raise ValueError('只有清理和重识别有已适配的确认步骤')
    action = body(receipt)
    if action.get('case_id') != plan['case_id'] or action.get('action') != plan['action'] or action.get('marker', {}).get('plan_digest') != digest(plan) or action.get('marker', {}).get('phase') != 'button_returned':
        raise ValueError('确认须绑定本计划已返回的原生动作发起回执')
    observed = body(inspection)
    if observed.get('identity', {}).get('userid') != plan['request']['expected_userid'] or str(observed.get('grid', {}).get('funcno')) != plan['request']['grid']:
        raise ValueError('确认检查账号或表格不符')
    if observed.get('projid') != 'WF_YBX' or observed.get('definitionCaptureComplete') is not True or observed.get('context', {}).get('serial') or observed['grid'].get('loading') is not False:
        raise ValueError('确认检查未就绪或当前有报销单上下文')
    definitions = [d for d in observed.get('buttonDefinitions', []) if d.get('caption') == plan['button_definition']['caption']]
    if definitions != [plan['button_definition']] or observed['grid'].get('records') != plan['scope']['grid_records']:
        raise ValueError('确认检查定义或记录数变化')
    row_ids, rows = observed['grid'].get('rowIds', []), observed['grid'].get('rows', [])
    if len(row_ids) != len(rows):
        raise ValueError('确认检查未取得原生行ID')
    selected = []
    for target in plan['targets']:
        matches = [(rid, row) for rid, row in zip(row_ids, rows) if native_field(row, target['native_key']) == target['native_value']]
        if len(matches) != 1 or matches[0][1] != target['native_row']:
            raise ValueError('确认检查目标行已变化')
        selected.append(str(matches[0][0]))
    if sorted(selected) != sorted(map(str, observed['grid'].get('selectedRowIds', []))):
        raise ValueError('确认检查实际勾选不是本次确切目标')
    dialogs = observed.get('dialogs', [])
    if len(dialogs) != 1 or not confirmation_text_matches(plan, dialogs[0].get('text', '')):
        raise ValueError('独立检查没有本次确切原生确认框')
    if plan['action'] == 'reidentify':
        target, context = plan['targets'][0], observed.get('context', {})
        expected = '&'.join([target['native_value'], target['source_sha256']+'.pdf', '.pdf', 'WF_YBX'])
        if context.get('currentFunc') not in ('113', '115') or context.get('selected') != target['native_value'] or context.get('selected_filecode') != target['native_value'] or str(context.get('selected_file_reference', '')).replace('＆','&') != expected:
            raise ValueError('重识别确认的113单票上下文不匹配')
    buttons = [b for b in dialogs[0].get('buttons', []) if re.sub(r'\s+', '', b.get('text', '')) == '继续' and b.get('disabled') is False]
    if len(buttons) != 1:
        raise ValueError('独立检查没有唯一可用的原生继续按钮')
    return True


def confirmation_text_matches(plan, value):
    if not isinstance(value, str):
        return False
    if plan['action'] == 'cleanup':
        return bool(plan['button_definition'].get('clickqueryhint')) and plan['button_definition']['clickqueryhint'] in value
    if plan['action'] != 'reidentify' or len(plan['targets']) != 1:
        return False
    filename = plan['targets'][0]['source_sha256']+'.pdf'
    pattern = r'您确定要重新识别序号为\[[^\]\r\n]{1,100}\],图片名称为\[('+re.escape(filename)+r')\s*\]的未识别图片吗？'
    # 展示序号可能截断；身份只用唯一完整源SHA文件名及独立113上下文。
    return len(re.findall(pattern, value)) == 1 and re.findall(r'[a-f0-9]{64}\.pdf', value) == [filename]


def action_script(plan, request_id, confirm=False):
    validate_plan(plan)
    if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', request_id):
        raise ValueError('request_id须为稳定ASCII标识')
    if plan.get('business_transport')=='native_http':
        from finance_native_retry import script
        return script(plan['request'],'confirm' if confirm else plan['action'],plan=plan,request_id=request_id,pending=confirm)
    if plan['action'] == 'refresh':
        if confirm:
            raise ValueError('刷新没有删除确认步骤')
        return refresh_script(plan, request_id)
    if confirm and plan['action'] not in ('cleanup', 'reidentify'):
        raise ValueError('确认步骤仅用于删除清理或原生重识别')
    return r'''(()=>{
 const p=PLAN,requestId=REQUEST_ID,confirm=CONFIRM,req=p.request,vis=e=>!!e&&e.getClientRects().length>0;
 const stable=v=>JSON.stringify(v&&typeof v==='object'?Array.isArray(v)?v.map(x=>JSON.parse(stable(x))):Object.fromEntries(Object.keys(v).sort().map(k=>[k,JSON.parse(stable(v[k]))])):v);
 if(location.origin!=='https://cwzh.ustc.edu.cn'||$.getProjID()!=='WF_YBX')throw Error('财务主机或项目不同');
 if(String($.UC.bindData('#0-userinfo.userid#')||'')!==req.expected_userid||String($.UC.bindData('#61-serialno#')||'').trim())throw Error('登录身份或报销单上下文改变');
 const element=document.getElementById('gridWF_YBX_'+req.grid);if(!element?.grid||!vis(element)||element.grid.hDiv.loading)throw Error('目标表未就绪');
 const grid=$(element),ids=grid.jqGrid('getDataIDs').map(String),all=ids.map(id=>({id,row:grid.jqGrid('getRowData',id)}));
 for(const name of ['onSelectRow','onSelectAll']){const fn=grid.jqGrid('getGridParam',name);if((typeof fn==='function'?String(fn):null)!==(p.selection_callbacks?.[name]??null))throw Error('原生选择回调变化');}
 const field=(r,k)=>r['t.'+k]??r[k]??'';
 const selected=()=>{const a=grid.jqGrid('getGridParam','selarrrow');if(!Array.isArray(a))throw Error('没有可靠勾选集合');return a.map(String).sort();};
 const chosen=p.targets.map(t=>{const matches=all.filter(x=>field(x.row,t.native_key)===t.native_value);if(matches.length!==1||stable(matches[0].row)!==stable(t.native_row))throw Error('目标行改变或不在本页');return matches[0];});
 const assertRecognitionContext=()=>{
  const target=p.targets[0],currentFunc=String($.UC.bindData('#0-CURRFUNC#')||''),multi=String($.UC.bindData('#113-multirows#')||'');
  const expectedRef=[target.native_value,target.source_sha256+'.pdf','.pdf','WF_YBX'].join('&'),normalizeRef=value=>String(value||'').replaceAll('＆','&');
  if(chosen.length!==1||!['113','115'].includes(currentFunc)||multi!==target.native_value||String($.UC.bindData('#113-t.filesequcode#')||'')!==target.native_value||normalizeRef($.UC.bindData('#113-t.tk_filecode#'))!==expectedRef||normalizeRef(field(chosen[0].row,'tk_filecode'))!==expectedRef)throw Error('原生单票上下文未准确绑定');
 };
 if(grid.jqGrid('getGridParam','records')!==p.scope.grid_records)throw Error('原生记录数变化，须独立回读');
 const winno=req.grid==='113'?'79':'39',defs=[];
 for(const [pageKey,page]of Object.entries($.page?.list||{}))for(const win of page.wins||[])if(String(win.winno)===winno)for(const b of win.func_btns||[])if(b.caption===p.button_definition.caption){const d={pageKey,winno};for(const k of BUTTON_KEYS)if(b[k]!==undefined)d[k]=typeof b[k]==='function'?String(b[k]):b[k];defs.push(d);}
 if(defs.length!==1||stable(defs[0])!==stable(p.button_definition))throw Error('原生动作定义变化');
 const dialogs=[...document.querySelectorAll('.ui-dialog')].filter(vis),registry=window.__ustcInvoiceRetry||(window.__ustcInvoiceRetry={});
 if(Object.hasOwn(registry,requestId))throw Error('原请求已经启动，只读恢复，不重发');
 if(confirm){
  if(stable(selected())!==stable(chosen.map(x=>x.id).sort()))throw Error('确认前已选目标变化');
  if(dialogs.length!==1)throw Error('原生确认框不唯一');
  if(p.action==='reidentify'){
   assertRecognitionContext();const message=dialogs[0].innerText,filename=p.targets[0].source_sha256+'.pdf';
   const match=[...message.matchAll(/您确定要重新识别序号为\[[^\]\r\n]{1,100}\],图片名称为\[([a-f0-9]{64}\.pdf)\s*\]的未识别图片吗？/g)];
   if(match.length!==1||match[0][1]!==filename||stable(message.match(/[a-f0-9]{64}\.pdf/g))!==stable([filename]))throw Error('重识别确认框源SHA与本票不同');
  }else if(!dialogs[0].innerText.includes(p.button_definition.clickqueryhint))throw Error('删除确认框与本次意图不同');
  // “继续”来自已留证的原生确认契约；出现其他按钮时停止，不猜测替代按钮。
  const buttons=[...dialogs[0].querySelectorAll('button')].filter(b=>vis(b)&&!b.disabled&&b.innerText.replace(/\s+/g,'')==='继续');if(buttons.length!==1)throw Error('真实继续按钮不唯一');
  registry[requestId]={case_id:p.case_id,action:'confirm',confirmation_for:p.action,plan_digest:PLAN_DIGEST,phase:'confirm_requested',targets:p.targets.map(t=>t.native_value)};
  buttons[0].click();registry[requestId].phase='confirm_button_returned';
 }else{
  if(dialogs.length)throw Error('存在未处理弹框');
  if(stable(selected())!==stable(p.before_selected_row_ids.map(String).sort()))throw Error('已有选择变化，不覆盖用户现场');
  const buttons=[...document.querySelectorAll('.foot_winWF_YBX_'+winno+' button[btnname]')].filter(b=>vis(b)&&!b.disabled&&b.getAttribute('btnname')===p.button_definition.caption);if(buttons.length!==1)throw Error('原生按钮不唯一');
  registry[requestId]={case_id:p.case_id,action:p.action,plan_digest:PLAN_DIGEST,phase:'selection_requested',targets:p.targets.map(t=>t.native_value)};
  grid.jqGrid('resetSelection');for(const c of chosen)grid.jqGrid('setSelection',c.id,true);
  if(stable(selected())!==stable(chosen.map(x=>x.id).sort()))throw Error('实际勾选与单票/清理目标不同');
  if(p.action==='reidentify'){
   // 原生113选行触发115详情后，CURRFUNC会变115；79按钮守卫及识别函数仍读取113。
   assertRecognitionContext();
  }
  registry[requestId].phase='button_requested';buttons[0].click();registry[requestId].phase='button_returned';
 }
 return{ok:true,case_id:p.case_id,action:confirm?'confirm':p.action,request_id:requestId,marker:registry[requestId],system_write:true,selection_write:!confirm,
  requires_independent_readback:true,requires_confirmation:!confirm&&['cleanup','reidentify'].includes(p.action),confirmation_for:confirm?p.action:null,deleted:false,reidentified:false,source_targets:p.targets};
})()'''.replace('PLAN_DIGEST', json.dumps(digest(plan))).replace('BUTTON_KEYS', json.dumps(BUTTON_KEYS)).replace('REQUEST_ID', json.dumps(request_id)).replace('CONFIRM', json.dumps(confirm)).replace('PLAN', json.dumps(plan, ensure_ascii=False))


def refresh_script(plan, request_id):
    return r'''(()=>{
 const p=PLAN,requestId=REQUEST_ID,vis=e=>!!e&&e.getClientRects().length>0;
 if(location.origin!=='https://cwzh.ustc.edu.cn'||$.getProjID()!=='WF_YBX'||String($.UC.bindData('#0-userinfo.userid#')||'')!==p.request.expected_userid)throw Error('财务项目或账号不同');
 if(String($.UC.bindData('#61-serialno#')||'').trim()||[...document.querySelectorAll('.ui-dialog')].some(vis))throw Error('存在报销单或未处理弹框');
 const grid=document.getElementById('gridWF_YBX_113');if(!vis(grid)||!grid.grid||grid.grid.hDiv.loading)throw Error('113表未就绪');
 const selected=$(grid).jqGrid('getGridParam','selarrrow');if(!Array.isArray(selected)||JSON.stringify([...selected].map(String).sort())!==JSON.stringify(p.before_selected_row_ids.map(String).sort()))throw Error('当前勾选已改变');
 const button=document.getElementById('gridWF_YBX_113_refresh'),expected=p.refresh_control;
 if(!vis(button)||button.tagName!==expected.tag||button.parentElement?.id!=='t_gridWF_YBX_113'||button.innerText.trim()!=='刷新'||button.getAttribute('onclick')!==expected.onclick)throw Error('原生刷新控件变化');
 const handlers=(typeof $._data==='function'?$._data(button,'events')?.click:[])||[];
 if(JSON.stringify(handlers.map(x=>String(x.handler)))!==JSON.stringify(expected.nativeClickHandlers))throw Error('原生刷新监听器变化');
 const registry=window.__ustcInvoiceRetry||(window.__ustcInvoiceRetry={});if(Object.hasOwn(registry,requestId))throw Error('原请求已启动，只读恢复，不重发');
 registry[requestId]={case_id:p.case_id,action:'refresh',plan_digest:PLAN_DIGEST,phase:'refresh_requested',targets:[]};button.click();registry[requestId].phase='refresh_button_returned';
 return{ok:true,case_id:p.case_id,action:'refresh',request_id:requestId,marker:registry[requestId],system_write:false,selection_write:false,query_refresh_requested:true,reidentified:false,requires_independent_readback:true};
})()'''.replace('PLAN_DIGEST', json.dumps(digest(plan))).replace('REQUEST_ID', json.dumps(request_id)).replace('PLAN', json.dumps(plan, ensure_ascii=False))


def parse_observed_time(value):
    if not isinstance(value, str):
        raise ValueError('回执必须有带时区的实际采集/执行时间')
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError('回执采集/执行时间不是ISO格式') from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError('回执采集/执行时间缺少时区')
    return result


def validate_readback_evidence(plan, pool_receipt, recognition_receipt, receipt):
    from finance_invoice_reconcile import grid_scope
    validate_plan(plan)
    req = plan['request']
    _, pool, ps = grid_scope(pool_receipt, '53', req['expected_userid'])
    _, recognition, rs = grid_scope(recognition_receipt, '113', req['expected_userid'])
    if not ps['complete'] or not rs['complete']:
        raise ValueError('处理后回读必须为完整票池和识别明细')
    expected_action = 'confirm' if plan['action'] in CONFIRM_ACTIONS else plan['action']
    expected_phase = {'confirm': 'confirm_button_returned', 'refresh': 'refresh_button_returned', 'reidentify': 'button_returned'}[expected_action]
    if plan.get('business_transport')=='native_http':
        expected_phase = 'confirm_http_received' if expected_action=='confirm' else 'refresh_http_received'
    if not isinstance(receipt, dict) or receipt.get('schema') != 'ustc-edge-operation-v2' or receipt.get('phase') != 'script_completed' or receipt.get('tab_id') != req['tab_id']:
        raise ValueError('处理后回读须引用本次成功动作的原始运行时回执')
    action = body(receipt)
    if (plan.get('business_transport')=='native_http' and expected_action=='confirm'
            and action.get('server_accepted')is False and action.get('server_status')=='error'
            and action.get('marker',{}).get('phase')=='confirm_http_rejected'):
        expected_phase='confirm_http_rejected'
    if action.get('case_id') != plan['case_id'] or action.get('action') != expected_action or action.get('marker', {}).get('plan_digest') != digest(plan) or action.get('marker', {}).get('phase') != expected_phase:
        raise ValueError('处理后回读动作、计划或执行阶段不符；cleanup/reidentify须引用confirm')
    if plan['action'] == 'release':
        if action.get('marker', {}).get('action') != 'release':
            raise ValueError('回读须引用原释放确认标记')
        from finance_invoice_reconcile import unwrap
        for capture in (pool_receipt, recognition_receipt):
            require_release_page(unwrap(capture))
    executed = parse_observed_time(receipt.get('executed_at_utc'))
    for label, scope in [('pool', ps), ('recognition', rs)]:
        observed = parse_observed_time(scope.get('observed_at'))
        baseline = parse_observed_time(plan['scope']['complete_'+label].get('observed_at'))
        if observed <= baseline or observed <= executed:
            raise ValueError('处理后'+label+'采集时间须晚于计划基线及本次动作完成时间')
    return {'pool': pool, 'recognition': recognition, 'pool_scope': ps, 'recognition_scope': rs,
            'action_evidence': {'action': expected_action, 'request_id': action.get('request_id'), 'executed_at_utc': receipt['executed_at_utc'],
                                'plan_digest': digest(plan), 'marker_phase': expected_phase}}


def readback(plan, pool_receipt, recognition_receipt, receipt):
    from finance_invoice_reconcile import invoice_number
    from finance_surface import parse_recognition_error
    verified = validate_readback_evidence(plan, pool_receipt, recognition_receipt, receipt)
    req, pool, recognition = plan['request'], verified['pool'], verified['recognition']
    rows = pool['rows'] if req['grid'] == '53' else recognition['rows']
    result = []
    for target in plan['targets']:
        exact = [r for r in rows if native_field(r, target['native_key']) == target['native_value']]
        source = {'invoice_number_candidates': [target['invoice_number']], 'invoice_code': target.get('invoice_code')}
        pool_matches = [r for r in pool['rows'] if source_matches(r, source)]
        recognition_matches = [r for r in recognition['rows'] if native_field(r, 'show_filename') == target.get('native_filename',target['source_sha256']+'.pdf')]
        reserved = target.get('recognition_error', {}).get('error_type') == 'duplicate_reserved_invoice' if target.get('recognition_error') else False
        absent = not exact and (plan['action'] != 'release' or not pool_matches)
        result.append({**target, 'native_record_absent': absent, 'native_target_fields_unchanged': exact == [target['native_row']], 'pool_rows': pool_matches, 'recognition_rows': recognition_matches,
            'recognition_errors': [parse_recognition_error(native_field(r,'show_err_msg')) for r in recognition_matches],
            'authenticated_pool_record': len(pool_matches)==1 and not recognition_matches and native_field(pool_matches[0],'tk_mod_flag')=='NORMAL' and native_field(pool_matches[0],'auth_rst_desc')=='正常(已认证)',
            'recognition_error_persists': not pool_matches and len(recognition_matches)==1 and native_field(recognition_matches[0],'filesequcode')==target['native_value'] and bool(text(native_field(recognition_matches[0],'show_err_msg'))),
            'local_state': ('预约仍受阻，仅本账号失败上传记录已清理' if reserved and not exact else
                            '原异常池记录已清理，尚未据此确认重传或认证' if plan['action']=='cleanup' and not exact else
                            '已离开来源账号票池' if plan['action']=='release' and absent else
                            '仍有识别记录，结果按完整回执判断' if recognition_matches else '已观察到同票号池记录' if pool_matches else '未观察到可归账记录，不能认定成功'),
            'reservation_released': False, 'reimbursement_or_payment_confirmed': False})
    current_keys = {native_field(r, 'tk_guid' if req['grid']=='53' else 'filesequcode') for r in rows}
    missing_protected = [key for key in plan['protected_native_ids'] if key not in current_keys]
    release_fields = {}
    if plan['action'] == 'release':
        before = plan['release_baseline']
        after = release_inventory(pool['rows'], recognition['rows'])
        target_guids = {target['native_value'] for target in plan['targets']}
        missing_protected = [
            {'grid': grid, 'native_value': key} for grid in ('53', '113')
            for key in sorted(before[grid].keys() | after[grid].keys())
            if (grid != '53' or key not in target_guids) and before[grid].get(key) != after[grid].get(key)
        ]
        release_fields = {'foreground': receipt.get('foreground'),
                          'release_foreground': receipt.get('release_foreground'),
                          'confirm_timing': receipt.get('timing')}
    return {**release_fields, 'schema': 'ustc-finance-invoice-retry-readback-v1', 'case_id': plan['case_id'], 'action': plan['action'],
        'action_evidence': verified['action_evidence'],
        **({'business_transport':'native_http','server_accepted':body(receipt).get('server_accepted'),
            'server_status':body(receipt).get('server_status'),'ocr_status':body(receipt).get('ocr_status')} if plan.get('business_transport')=='native_http' else {}),
        'complete': True, 'targets': result,
        'all_targets_authenticated': bool(result) and all(r['authenticated_pool_record'] for r in result),
        'all_targets_have_recognition_error': bool(result) and all(r['recognition_error_persists'] for r in result), 'all_target_records_absent': bool(result) and all(r['native_record_absent'] for r in result),
        'protected_record_changes': missing_protected, 'protected_records_unchanged': not missing_protected,
        'system_write': False, 'reservation_released': False, 'retry_automatically': False}


def run_browser(source, request, output, operation_kind='read', keep_internal_tab=False):
    output = Path(output)
    script = output.with_suffix('.js')
    if output.exists() or script.exists():
        raise ValueError('回执或脚本已存在，保留原标记而不重放')
    script.parent.mkdir(parents=True, exist_ok=True)
    with script.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(source)
    from registered_page_owner import RegisteredPageOwner
    RegisteredPageOwner.before_child_dispatch(request['tab_id'])
    subprocess.run([sys.executable, str(ROOT/'tools/edge_runtime.py'), str(script), '--tab-id', request['tab_id'],
                    '--output', str(output), '--quiet', '--timeout', '60', '--operation-kind', operation_kind]+(['--keep-internal-tab'] if keep_internal_tab else []), check=False)
    if not output.exists():
        raise RuntimeError('桥接没有回执；不重发')
    return load(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['inspect', 'preview', *PLAN_ACTIONS, 'confirm', 'readback', 'recover'])
    for name in ('request', 'manifest', 'pool', 'recognition', 'inspection', 'plan', 'receipt'):
        parser.add_argument('--'+name, type=Path)
    parser.add_argument('--plan-sha256')
    parser.add_argument('--receipt-sha256')
    parser.add_argument('--request-id')
    parser.add_argument('--native-http',action='store_true')
    parser.add_argument('--bundle',type=Path)
    parser.add_argument('--original-runtime',type=Path)
    parser.add_argument('--original-runtime-sha256')
    parser.add_argument('--original-action')
    parser.add_argument('--execute', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.execute and args.command not in (*PLAN_ACTIONS, 'confirm'):
        raise ValueError('只读/预览动作不接受execute')
    if args.output.exists():
        raise ValueError('输出已存在；不覆盖或重放')
    def require(*names):
        if any(getattr(args, name) is None for name in names):
            raise ValueError('缺少参数：' + ', '.join('--'+n.replace('_','-') for n in names))
    def reference(path):
        return {'path': str(path.resolve()), 'sha256': sha(path)}
    if args.command == 'inspect':
        require('request')
        request = validate_request(load(args.request))
        from finance_native_retry import script as native_script
        result = run_browser(native_script(request,request_id=args.request_id) if args.native_http else inspect_script(request, args.request_id), request, args.output.parent/'native.json')
        write(args.output, result)
    elif args.command == 'preview':
        require('request', 'manifest', 'pool', 'recognition', 'inspection')
        names = ('request', 'manifest', 'pool', 'recognition', 'inspection')
        started, clock = datetime.now(timezone.utc), time.monotonic()
        result = preview(*(load(getattr(args, n)) for n in names))
        if result['action'] == 'release':
            result['timing'] = phase_timing(started, clock, 'preview')
        result['inputs_evidence'] = {n: reference(getattr(args, n)) for n in names}
        write(args.output, result)
    else:
        require('plan', 'plan_sha256')
        if sha(args.plan) != args.plan_sha256:
            raise ValueError('计划文件SHA不符')
        plan = validate_plan(load(args.plan))
        verify_plan_evidence(plan)
        if args.command == 'readback':
            require('pool', 'recognition', 'receipt', 'receipt_sha256')
            if sha(args.receipt) != args.receipt_sha256:
                raise ValueError('本次动作回执SHA不符')
            for name in ('pool', 'recognition'):
                if sha(getattr(args, name)) == plan['inputs_evidence'][name]['sha256']:
                    raise ValueError('不能把操作前原回执当作处理后独立回读')
            started, clock = datetime.now(timezone.utc), time.monotonic()
            pool, recognition, receipt = (load(path) for path in (args.pool, args.recognition, args.receipt))
            result = readback(plan, pool, recognition, receipt)
            if plan['action'] == 'release':
                result['timing'] = release_timing(receipt, phase_timing(started, clock, 'readback'), pool, recognition)
            result['inputs_evidence'] = {n: reference(getattr(args, n)) for n in ('plan', 'pool', 'recognition', 'receipt')}
            write(args.output, result)
        elif args.command == 'recover':
            require('request_id')
            if plan.get('business_transport')=='native_http':
                require('original_runtime','original_runtime_sha256','original_action')
                from finance_native_retry import recover_original
                result=recover_original(plan,args.request_id,args.original_action,args.original_runtime,args.original_runtime_sha256)
            else:
                result = run_browser(inspect_script(plan['request'], args.request_id), plan['request'], args.output.parent/'native.json')
            write(args.output, result)
        else:
            require('request_id')
            if args.command != 'confirm':
                validate_plan(plan, args.command)
            else:
                require('receipt', 'receipt_sha256', 'inspection')
                if sha(args.receipt) != args.receipt_sha256:
                    raise ValueError('删除发起回执SHA不符')
                validate_confirm_evidence(plan, load(args.receipt), load(args.inspection))
            source = action_script(plan, args.request_id, args.command == 'confirm')
            if not args.execute:
                result = {'ok': True, 'case_id': plan['case_id'], 'action': args.command, 'planned_only': True, 'executed': False, 'system_write': False, 'plan_digest': digest(plan)}
                write(args.output, result)
            else:
                started, clock = datetime.now(timezone.utc), time.monotonic()
                release = plan['action'] == 'release'
                if release:
                    from operator_support import bundle
                    require('bundle')
                    _, paths = bundle(args.bundle)
                    authorization = require_live_release_authorization(plan, paths['case'])
                    foreground_before = foreground_sample()
                # A frozen plan/action is single-use even if a caller changes request_id or output.
                intent_key = digest({'case_id': plan['case_id'], 'plan_digest': digest(plan), 'action': args.command})
                intent_path = ROOT/'.local/invoice_retry_intents'/plan['case_id']/(intent_key+'.json')
                if release:
                    if args.command == 'confirm':
                        intent_key = digest({'case_id': plan['case_id'], 'action': 'release-confirm',
                                             'authorization': authorization})
                    intent_path = paths['state'].parent/'pool_release_intents'/(intent_key+'.json')
                if intent_path.exists():
                    raise ValueError('该计划动作已有持久意图；只读恢复或独立回读，不重发')
                intent = {'case_id': plan['case_id'], 'action': args.command, 'request_id': args.request_id, 'plan': reference(args.plan), 'plan_digest': digest(plan), 'created_at': datetime.now(timezone.utc).isoformat(), 'output': str(args.output.resolve())}
                if plan.get('business_transport')=='native_http':
                    from operator_support import bundle
                    from assistant_api import read_json
                    if not args.bundle:raise ValueError('HTTP清理须绑定本案operator')
                    _, paths=bundle(args.bundle)
                    if args.command=='confirm':
                        from reimburse import begin_write
                        from finance_native_retry import pending_schema
                        schema = pending_schema(plan['action'])
                        begin_write(paths,read_json(paths['form']),'invoice:http-'+plan['action'],args.output.parent,
                            {'schema':schema,'plan':str(args.plan.resolve()),'plan_sha256':sha(args.plan)})
                    elif (paths['state'].parent/'pending_write.json').exists():raise ValueError('已有未核写入，先恢复原任务')
                write(intent_path, intent)
                result = run_browser(source, plan['request'], args.output.parent/'native.json',
                                     'browser-local' if args.command == 'refresh' or release and args.command == 'release' else 'write')
                if release:
                    foreground_after, foreground_error = None, None
                    try:
                        foreground_after = foreground_sample()
                    except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as error:
                        foreground_error = str(error)
                    unchanged = None if foreground_after is None else foreground_before == foreground_after
                    result['foreground'] = {'before': foreground_before, 'after': foreground_after,
                                            'unchanged': unchanged, 'requested_focus': False,
                                            'status': {True: '静默达标', False: '静默未达标', None: '静默未核实'}[unchanged]}
                    if foreground_error:
                        result['foreground']['error'] = foreground_error
                    timing = phase_timing(started, clock, args.command)
                    stage = {k: None for k in ('inspect', 'preview', 'release', 'confirm', 'readback')}
                    baseline = [load(plan['inputs_evidence'][key]['path']) for key in ('pool', 'recognition', 'inspection')]
                    if args.command == 'confirm':
                        armed = load(args.receipt).get('timing') or {}
                        stage['release'] = armed.get('stages_seconds', {}).get('release')
                        baseline.append(load(args.inspection))
                        result['release_foreground'] = load(args.receipt).get('foreground')
                    durations = [elapsed_receipt(item) for item in baseline]
                    if None not in durations:
                        stage['inspect'] = round(sum(durations), 3)
                    stage['preview'] = (plan.get('timing') or {}).get('total_seconds')
                    stage[args.command] = timing['total_seconds']
                    starts = [item.get('created_at_utc') for item in baseline]
                    timing.update(stages_seconds=stage, sequence_started_at_utc=min(starts) if all(starts) else None)
                    result['timing'] = timing
                write(args.output, result)
    try:
        success = body(result).get('ok') is True
    except ValueError:
        success = result.get('ready', result.get('complete', False)) is True
    print(json.dumps({'ok': success, 'output': str(args.output), 'command': args.command}, ensure_ascii=False))
    return 0 if success else 1


if __name__ == '__main__':
    raise SystemExit(main())
