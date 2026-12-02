/* Native Messaging只接本机工具；普通网页不能发送消息或任意指定URL。 */
'use strict';
const HOST = 'cn.edu.ustc.reimbursement';
const ENTRY = 'https://cwzh.ustc.edu.cn/YBX/main.jsp';
const SYNTHETIC = false; // 仅独立测试包生成时切换，正式包始终false。
const SYNTHETIC_URL = null;
const BUILD_SHA = null; // 安装包注入源码身份；未构建的目录不能冒认已安装版本。
let port = null;
let queue = Promise.resolve();
// 队列可能被一个卡死的页面执行永久堵住，救援操作因此绕过队列。
const RESCUE_OPERATIONS = new Set(['ping', 'tab-close', 'reload']);
// 单个操作的上限：超时只解除队列继续办后续请求，既不重发也不假装成功。
const OPERATION_DEADLINE_MS = 25000;
const KNOWN_ERRORS = ['invalid_tab', 'finance_tab_not_unique_or_wrong_origin', 'tab_window_mismatch',
  'tab_namespace_mismatch', 'no_existing_browser_window', 'invalid_evaluate', 'wrong_origin',
  'invalid_native_response', 'invalid_create', 'wrong_window_type', 'user_selection_changed',
  'synthetic_operation_disabled', 'invalid_packet', 'request_expired', 'unsupported_operation',
  'operation_timeout','tab_discarded','frozen_tab_not_woken','relocation_target_not_isolated_frozen','relocation_result_unknown','verification_page_not_bound'];

function errorCode(error) {
  return KNOWN_ERRORS.includes(error.message) ? error.message : 'native_error';
}

function withDeadline(promise, ms) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => { timer = setTimeout(() => reject(new Error('operation_timeout')), ms); })
  ]).finally(() => clearTimeout(timer));
}

// 只关闭本项目财务标签：窗口须与同次inventory一致，其他站点标签一律不碰。
async function rescueDispatch(message) {
  if (!message || message.schema !== 'ustc-native-edge-v1' || !/^[a-f0-9]{32}$/.test(message.id)) throw new Error('invalid_packet');
  if (Date.now() / 1000 > message.expires_at) throw new Error('request_expired');
  const args = message.arguments || {};
  if (message.operation === 'ping') return {pong: true, observed_at: Date.now()};
  if (message.operation !== 'tab-close') throw new Error('unsupported_operation');
  const tab = await target(args.tab_id, 'finance', args.expected_window_id ?? null);
  const origin = new URL(tab.url).origin;
  await chrome.tabs.remove(tab.id);
  return {tab_id: String(tab.id), window_id: String(tab.windowId), closed: true, origin};
}

function allowed(raw, scope = 'access') {
  try {
    const u = new URL(raw);
    if (scope === 'finance') return u.origin === 'https://cwzh.ustc.edu.cn' &&
      ['/YBX/main.jsp', '/WBX/main.jsp', '/WFManager/home2.jsp'].includes(u.pathname.split(';')[0]);
    if (['https://cwzh.ustc.edu.cn', 'http://cwzh.ustc.edu.cn'].includes(u.origin)) return true;
    if (u.origin === 'https://id.ustc.edu.cn' && u.pathname.replace(/;jsessionid=[^/]+/ig, '') === '/cas/login') {
      const service = new URL(u.searchParams.get('service'));
      return ['https://cwzh.ustc.edu.cn', 'http://cwzh.ustc.edu.cn'].includes(service.origin) &&
        ['/WFManager/home2.jsp', '/YBX/main.jsp'].includes(service.pathname.replace(/;jsessionid=[^/]+/ig, ''));
    }
    return false;
  } catch (_) { return false; }
}

async function target(id, scope = 'access', expectedWindowId = null) {
  let tabs;
  if (id == null) tabs = (await chrome.tabs.query({})).filter(t => allowed(t.url, scope));
  else {
    if (!/^[0-9]+$/.test(String(id))) throw new Error('invalid_tab');
    tabs = [await chrome.tabs.get(Number(id))];
  }
  if (tabs.length !== 1 || !allowed(tabs[0].url, scope)) throw new Error('finance_tab_not_unique_or_wrong_origin');
  if (expectedWindowId !== null && (!/^[0-9]+$/.test(String(expectedWindowId)) || String(tabs[0].windowId) !== String(expectedWindowId))) throw new Error('tab_window_mismatch');
  return tabs[0];
}

function sessionHost(raw) {
  try { return ['cwzh.ustc.edu.cn', 'id.ustc.edu.cn'].includes(new URL(raw).hostname); }
  catch (_) { return false; }
}

function tabSummary(tab) {
  const u = new URL(tab.url);
  return {window_id: String(tab.windowId), tab_id: String(tab.id), loading: tab.status === 'loading',
    path: u.origin + u.pathname.split(';')[0], active: !!tab.active, discarded: !!tab.discarded,
    frozen: typeof tab.frozen === 'boolean' ? tab.frozen : null,
    auto_discardable: typeof tab.autoDiscardable === 'boolean' ? tab.autoDiscardable : null};
}

async function tidyCloseTab(args) {
  if (SYNTHETIC) throw Error('synthetic_operation_disabled');
  if (!args.expected_epoch || !/^\d+$/.test(args.tab_id) || !/^\d+$/.test(args.expected_window_id) ||
      ['active', 'discarded', 'frozen'].some(key => typeof args[key] !== 'boolean' && args[key] !== null))
    throw Error('invalid_tab');
  const tab = await target(args.tab_id, 'access', args.expected_window_id);
  const window = await chrome.windows.get(tab.windowId);
  const current = await target(args.tab_id, 'access', args.expected_window_id);
  const snapshot = tabSummary(current);
  if (window.type !== 'normal' || current.url !== tab.url || snapshot.loading ||
      (current.active && window.focused) ||
      ['path', 'active', 'discarded', 'frozen'].some(key => snapshot[key] !== args[key]))
    throw Error('user_selection_changed');
  await chrome.tabs.remove(tab.id);
  return {tab_id: String(tab.id), window_id: String(tab.windowId), closed: true};
}

async function inventory() {
  const wins = await chrome.windows.getAll({populate: true, windowTypes: ['normal']});
  const allTabs = await chrome.tabs.query({});
  if (!wins.length) throw new Error('no_existing_browser_window');
  return {
    all_tab_ids: allTabs.map(t => String(t.id)), all_tab_count: allTabs.length,
    tab_inventory_complete: true, tab_inventory_scope: 'extension_visible_profile_tabs', window_inventory_scope: 'normal',
    edge_frontmost: wins.some(w => w.focused),
    windows: wins.map(w => ({window_id: String(w.id), visible: w.state !== 'minimized', minimized: w.state === 'minimized',
      focused: !!w.focused, active_tab_id: String((w.tabs.find(t => t.active) || {}).id || '')})),
    tabs: wins.flatMap(w => w.tabs.filter(t => allowed(t.url)).map(tabSummary)),
    session_tabs: wins.flatMap(w => w.tabs.filter(t => sessionHost(t.url)).map(t => ({
      ...tabSummary(t), finance_scope: allowed(t.url), foreground: !!(w.focused && t.active)
    })))
  };
}

async function evaluate(args) {
  if (!['finance', 'access'].includes(args.scope) || typeof args.source !== 'string') throw new Error('invalid_evaluate');
  let tab = await target(args.tab_id, args.scope, args.expected_window_id ?? null);
  if(tab.frozen===true){await wakeFinanceTab(args);tab=await target(args.tab_id,args.scope,args.expected_window_id??null);}
  if(tab.active&&tab.autoDiscardable!==false)await chrome.tabs.update(tab.id,{autoDiscardable:false});
  const values = await chrome.scripting.executeScript({target: {tabId: tab.id}, world: 'MAIN', injectImmediately: true,
    func: (source, scope) => {
      // 导航发生在tabs.get之后也必须再核对；不放宽站点CSP或认证限制。
      const u = new URL(location.href);
      let valid = ['https://cwzh.ustc.edu.cn', 'http://cwzh.ustc.edu.cn'].includes(u.origin);
      if (scope === 'finance') valid = u.origin === 'https://cwzh.ustc.edu.cn' && u.pathname.split(';')[0] === '/YBX/main.jsp';
      else if (u.origin === 'https://id.ustc.edu.cn' && u.pathname.replace(/;jsessionid=[^/]+/ig, '') === '/cas/login') {
        try { valid = ['https://cwzh.ustc.edu.cn', 'http://cwzh.ustc.edu.cn'].includes(new URL(u.searchParams.get('service')).origin); } catch (_) { valid = false; }
      }
      if (!valid) throw new Error('wrong_origin');
      return (0, eval)(source);
    }, args: [args.source, args.scope]});
  if (values.length !== 1 || typeof values[0].result !== 'string') throw new Error('invalid_native_response');
  return values[0].result;
}

async function portalAccess(args) {
  if(Object.keys(args).some(k=>!['tab_id','expected_window_id','expected_epoch','action'].includes(k))||!['inspect','upgrade','observe-login'].includes(args.action))throw Error('invalid_evaluate');
  const tab=await target(args.tab_id,'access',args.expected_window_id??null);
  const surface = new URL(tab.url);
  const path = surface.pathname.split(';')[0];
  if (args.action === 'observe-login') {
    if (!args.expected_epoch || !/^\d+$/.test(String(args.tab_id)) || surface.username || surface.password) throw Error('invalid_evaluate');
    let state = 'original_page_unverified';
    if (tab.discarded || tab.frozen || tab.status === 'loading') state = 'original_tab_loading';
    else if (surface.origin === 'https://id.ustc.edu.cn' && path === '/cas/login') {
      const targets = surface.searchParams.getAll('service');
      if (targets.length !== 1 || new URL(targets[0]).username || new URL(targets[0]).password) throw Error('wrong_origin');
      state = 'owner_login_pending';
    }
    else if (['https://cwzh.ustc.edu.cn','http://cwzh.ustc.edu.cn'].includes(surface.origin) && path === '/WFManager/home2.jsp') state = 'finance_home';
    else if (surface.origin === 'https://cwzh.ustc.edu.cn' && path === '/YBX/main.jsp') {
      const values = await chrome.scripting.executeScript({target:{tabId:tab.id},world:'MAIN',func:() => {
        if (location.origin !== 'https://cwzh.ustc.edu.cn' || location.pathname.split(';')[0] !== '/YBX/main.jsp') return 'original_page_unverified';
        return globalThis.$?.getProjID?.() === 'WF_YBX' ? 'ready' : 'finance_loading';
      }});
      if (values.length !== 1 || !['original_page_unverified','finance_loading','ready'].includes(values[0].result)) throw Error('invalid_native_response');
      state = values[0].result;
    }
    const current = await chrome.tabs.get(tab.id);
    if (current.windowId !== tab.windowId || current.url !== tab.url) throw Error('tab_window_mismatch');
    return JSON.stringify({state,login_verified:state === 'ready',tab_id:String(tab.id),window_id:String(tab.windowId)});
  }
  if (surface.username || surface.password || path !== '/WFManager/home2.jsp') throw Error('wrong_origin');
  if (surface.origin === 'http://cwzh.ustc.edu.cn') {
    if (args.action === 'inspect') return JSON.stringify({state:'finance_home', path:surface.origin + path, login_verified:false});
    if (args.action !== 'upgrade') throw Error('wrong_origin');
    await chrome.tabs.update(tab.id, {url:'https://cwzh.ustc.edu.cn/WFManager/home2.jsp'});
    return JSON.stringify({state:'secure_finance_entry'});
  }
  if (surface.origin !== 'https://cwzh.ustc.edu.cn' || args.action === 'upgrade') throw Error('wrong_origin');
  const values=await chrome.scripting.executeScript({target:{tabId:tab.id},world:'MAIN',injectImmediately:true,func:action=>{
    const path=location.pathname.replace(/;jsessionid=[^/]+/ig,'');
    if(location.origin!=='https://cwzh.ustc.edu.cn'||path!=='/WFManager/home2.jsp')throw Error('wrong_origin');
    if(action==='inspect'){
      const loading = document.readyState !== 'complete' && !document.getElementById('YBX');
      return JSON.stringify({state:loading?'finance_portal_loading':'finance_home',path:location.origin+path,login_verified:false});
    }
    // 门户只读；进入子系统改走portal-open-entry另开标签，门户标签本身不导航。
    throw Error('invalid_evaluate');
  },args:[args.action]});
  if(values.length!==1||typeof values[0].result!=='string')throw Error('invalid_native_response');
  return values[0].result;
}

// 门户页只读不导航：在门户页内按登记契约核对入口，把学校签发的入口在同窗口另开后台标签（与门户原生WINOPEN一致）。
// 入口地址只在浏览器内使用，不回传、不落盘；回执只有新标签身份及门户是否原样。
const PORTAL_ENTRY_KEYS=['label','project','mode','entry_path','query_keys'];
function validPortalEntry(entry){
  return entry&&typeof entry==='object'&&!Array.isArray(entry)&&Object.keys(entry).every(k=>PORTAL_ENTRY_KEYS.includes(k))&&
    typeof entry.label==='string'&&entry.label.trim()===entry.label&&entry.label.length>0&&entry.label.length<=20&&
    /^[A-Za-z0-9_]{2,32}$/.test(entry.project||'')&&['WINOPEN','frame'].includes(entry.mode)&&
    /^\/[A-Za-z0-9_]{2,32}\/main2\.jsp$/.test(entry.entry_path||'')&&Array.isArray(entry.query_keys)&&entry.query_keys.length>0&&
    entry.query_keys.length<=4&&entry.query_keys.every(k=>/^[A-Za-z]{2,16}$/.test(k));
}

async function portalOpenEntry(args){
  if(Object.keys(args).some(k=>!['tab_id','expected_window_id','expected_epoch','entry','expected_userid'].includes(k))||!validPortalEntry(args.entry)||
     (args.expected_userid!=null&&!/^[A-Za-z0-9]{2,40}$/.test(String(args.expected_userid))))throw Error('invalid_evaluate');
  const tab=await target(args.tab_id,'access',args.expected_window_id??null);
  const surface=new URL(tab.url);
  if(surface.origin!=='https://cwzh.ustc.edu.cn'||surface.pathname.split(';')[0]!=='/WFManager/home2.jsp'||surface.username||surface.password)throw Error('wrong_origin');
  if(tab.discarded||tab.frozen===true||tab.status==='loading')throw Error('portal_tab_not_ready');
  const values=await chrome.scripting.executeScript({target:{tabId:tab.id},world:'MAIN',injectImmediately:true,func:(entry,userid)=>{
    const path=location.pathname.replace(/;jsessionid=[^/]+/ig,'');
    if(location.origin!=='https://cwzh.ustc.edu.cn'||path!=='/WFManager/home2.jsp')return {state:'portal_not_current'};
    if(userid&&typeof window.jQuery?.UC?.bindData==='function'){
      const current=window.jQuery.UC.bindData('#0-userinfo.userid#');
      if(typeof current==='string'&&current&&current!==userid)return {state:'portal_account_mismatch'};
    }
    const links=[...document.querySelectorAll('a')].filter(a=>a.textContent.trim()===entry.label&&a.getClientRects().length);
    const changed=reason=>({state:'finance_entry_contract_changed',reason,matches:links.length});
    if(links.length!==1)return changed('入口数量变化');
    const href=(links[0].getAttribute('href')||'').match(/^javascript:\s*navToPrj\(\s*(['"])([A-Za-z0-9_]+)\1\s*\)\s*;?$/);
    if(!href||href[2]!==entry.project)return changed('入口链接变化');
    const raw=document.getElementById(entry.project)?.getAttribute('url')||'';
    const mode=raw.startsWith('WINOPEN')?'WINOPEN':raw.startsWith('ERPURL')?'ERPURL':'frame';
    if(!raw||mode!==entry.mode)return changed('入口形态变化');
    let next;
    try{next=new URL(mode==='frame'?raw:raw.slice(mode.length),location.href);}catch(_){return changed('目标地址变化');}
    const keys=[...next.searchParams.keys()].sort();
    if(next.origin!==location.origin||next.pathname!==entry.entry_path||next.username||next.password||next.hash||
       JSON.stringify(keys)!==JSON.stringify([...entry.query_keys].sort())||keys.some(k=>!next.searchParams.get(k)))return changed('目标地址或参数变化');
    return {state:'portal_entry_available',href:next.href};
  },args:[args.entry,args.expected_userid??null]});
  if(values.length!==1||!values[0].result||typeof values[0].result.state!=='string')throw Error('invalid_native_response');
  const checked=values[0].result;
  if(checked.state!=='portal_entry_available')return JSON.stringify({state:checked.state,reason:checked.reason??null,matches:checked.matches??null,
    portal_tab_id:String(tab.id),window_id:String(tab.windowId),new_tab_created:false,portal_navigation_requested:false});
  const href=new URL(checked.href);
  if(href.origin!=='https://cwzh.ustc.edu.cn'||href.pathname!==args.entry.entry_path)throw Error('wrong_origin');
  const before=await chrome.tabs.get(tab.id);
  if(before.url!==tab.url||before.windowId!==tab.windowId)throw Error('tab_window_mismatch');
  const created=await chrome.tabs.create({windowId:tab.windowId,index:typeof tab.index==='number'?tab.index+1:undefined,url:href.href,active:false});
  await chrome.tabs.update(created.id,{autoDiscardable:false});
  const after=await chrome.tabs.get(tab.id);
  return JSON.stringify({state:'finance_entry_opened',transport:'native_entry_new_tab',entry_project:args.entry.project,
    new_tab_id:String(created.id),window_id:String(created.windowId),portal_tab_id:String(tab.id),
    portal_preserved:after.url===tab.url&&after.windowId===tab.windowId,portal_navigation_requested:false,
    foreground_requested:false,ui_actions_executed:false,system_write:false});
}

function isRecoverableFinancePage(url, scope) {
  const {origin, pathname} = new URL(url);
  const path = pathname.split(';')[0];
  if (path === '/WF_YB4_6/main.jsp' || path === '/WF_YB4_6/login.html')
    return scope === 'access' && origin === 'https://cwzh.ustc.edu.cn';
  return ['/YBX/main.jsp', ...(scope === 'access'
    ? ['/cas/login', '/YBX/login.html', '/WFManager/home2.jsp'] : [])].includes(path);
}

async function wakeFinanceTab(args){
  if(Object.keys(args).some(k=>!['tab_id','expected_window_id','expected_epoch','scope','source'].includes(k)))throw Error('invalid_evaluate');
  const tab=await target(args.tab_id,args.scope==='access'?'access':'finance',args.expected_window_id??null);
  if (!isRecoverableFinancePage(tab.url, args.scope)) throw Error('wrong_origin');
  if(tab.discarded)throw Error('tab_discarded');
  const win=await chrome.windows.get(tab.windowId,{populate:true});
  const active=(win.tabs||await chrome.tabs.query({windowId:tab.windowId})).find(t=>t.active);
  if(!active||active.id!==tab.id)throw Error('user_selection_changed');
  const before={frozen:tab.frozen??null,auto_discardable:tab.autoDiscardable??null};
  await chrome.tabs.update(tab.id,{autoDiscardable:false,active:true});
  let after=await chrome.tabs.get(tab.id),helper=null,helperClosed=false;
  if(after.frozen===true){
    // 固定空白辅助页只在本窗口短暂切换；不导航原财务页、不把窗口置前。
    helper=await chrome.tabs.create({windowId:tab.windowId,url:'about:blank',active:true});
    const selected=(await chrome.tabs.query({windowId:tab.windowId,active:true}))[0];
    if(!selected||selected.id!==helper.id)throw Error('user_selection_changed');
    await chrome.tabs.update(tab.id,{active:true,autoDiscardable:false});
    const check=await chrome.tabs.get(helper.id),current=(await chrome.tabs.query({windowId:tab.windowId,active:true}))[0];
    if(current?.id===tab.id&&check.windowId===tab.windowId&&check.url==='about:blank'){await chrome.tabs.remove(helper.id);helperClosed=true;}
    for(let i=0;i<20;i++){after=await chrome.tabs.get(tab.id);if(after.frozen!==true)break;await new Promise(r=>setTimeout(r,50));}
  }
  if(after.frozen===true||after.discarded)throw Error('frozen_tab_not_woken');
  return{tab_id:String(tab.id),window_id:String(tab.windowId),before,after:{frozen:after.frozen??null,auto_discardable:after.autoDiscardable??null},
    woken:after.frozen===false,helper_tab_id:helper?String(helper.id):null,helper_closed:helperClosed,foreground_requested:false,
    navigation_requested:false,page_script_executed:false,business_replayed:false,system_write:false};
}

async function relocateFinanceTab(args){
  if(SYNTHETIC)throw Error('synthetic_operation_disabled');
  if(Object.keys(args).some(k=>!['tab_id','expected_window_id','expected_epoch','scope','expected_active_tab_id'].includes(k))||!args.expected_window_id || args.scope && !['finance','access'].includes(args.scope))throw Error('invalid_create');
  const tab=await target(args.tab_id,args.scope==='access'?'access':'finance',args.expected_window_id);
  if (!isRecoverableFinancePage(tab.url, args.scope)) throw Error('wrong_origin');
  const old=await chrome.windows.get(tab.windowId,{populate:true});
  // 混合窗口只移走后台原页，必须绑定同次盘点的活动标签；不切用户当前页。
  const selection=args.expected_active_tab_id;
  const isolated=old.tabs?.length===1&&old.tabs[0].id===tab.id&&tab.active;
  const inactive=selection!==undefined&&/^[0-9]+$/.test(String(selection))&&!tab.active&&
    String(selection)!==String(tab.id)&&old.tabs?.some(t=>t.active&&String(t.id)===String(selection));
  if(selection!==undefined&&!inactive)throw Error('user_selection_changed');
  if(old.type!=='normal'||(!isolated&&!inactive)||tab.discarded||tab.frozen!==true)throw Error('relocation_target_not_isolated_frozen');
  const created=await chrome.windows.create({tabId:tab.id,type:'normal',focused:false});
  const after=await chrome.tabs.get(tab.id);
  if(created.focused===true||after.windowId!==created.id||after.url!==tab.url)throw Error('relocation_result_unknown');
  if(inactive){
    const source=await chrome.windows.get(tab.windowId,{populate:true});
    if(!source.tabs?.some(t=>t.active&&String(t.id)===String(selection)))throw Error('relocation_result_unknown');
  }
  await chrome.tabs.update(tab.id,{autoDiscardable:false,active:true});
  let observed=await chrome.tabs.get(tab.id);
  for(let i=0;i<20&&observed.frozen===true;i++){await new Promise(r=>setTimeout(r,50));observed=await chrome.tabs.get(tab.id);}
  return{tab_id:String(tab.id),old_window_id:String(tab.windowId),window_id:String(created.id),relocated:true,
    woken:observed.frozen===false,source_active_tab_id:inactive?String(selection):null,
    source_active_tab_preserved:inactive?true:null,foreground_requested:false,navigation_requested:false,business_replayed:false,system_write:false};
}

async function showVerification(args, approver=false){
  const allowed=['tab_id','expected_window_id','expected_epoch','serial','expected_userid',...(approver?['node_id']:[])];
  const node=approver?args.node_id:'508';
  if(Object.keys(args).some(k=>!allowed.includes(k))||!/^\d+$/.test(args.serial||'')||!/^\d+$/.test(node||'')||!(/^[A-Za-z0-9]{2,40}$/).test(args.expected_userid||''))throw Error('invalid_evaluate');
  const tab=await target(args.tab_id,'finance',args.expected_window_id);
  const values=await chrome.scripting.executeScript({target:{tabId:tab.id},world:'MAIN',injectImmediately:true,
    func:(serial,userid,node)=>{const visible=e=>!!e?.getClientRects().length;
      return location.origin==='https://cwzh.ustc.edu.cn'&&location.pathname==='/YBX/main.jsp'&&window.$?.getProjID()==='WF_YBX'&&
        $.UC.bindData('#0-userinfo.userid#')===userid&&$.UC.bindData('#61-serialno#')===serial&&String($.UC.bindData('#61-node_id#'))===node&&visible(document.getElementById('formWF_YBX_1362_t-code'));},
    args:[args.serial,args.expected_userid,node]});
  if(values.length!==1||values[0].result!==true)throw Error('verification_page_not_bound');
  await chrome.tabs.update(tab.id,{active:true,autoDiscardable:false});
  await chrome.windows.update(tab.windowId,{focused:true,state:'normal'});
  return{shown:true,tab_id:String(tab.id),window_id:String(tab.windowId),serial:args.serial,...(approver?{node_id:node}:{}),verification_only:true,code_read:false,code_entered:false,approval_requested:false};
}

async function createPage(args, entry = ENTRY) {
  if (typeof args.silent !== 'boolean' || !/^[0-9]+$/.test(String(args.window_id))) throw new Error('invalid_create');
  const before = await chrome.windows.get(Number(args.window_id), {populate: true});
  if (before.type !== 'normal') throw new Error('wrong_window_type');
  const original = before.tabs.find(t => t.active);
  if (!original || String(original.id) !== args.active_tab_id) throw new Error('user_selection_changed');
  const created = await chrome.tabs.create({windowId: before.id, url: entry, active: !args.silent});
  let restored = args.silent;
  if (!args.silent) {
    const now = (await chrome.tabs.query({windowId: before.id, active: true}))[0];
    if (now && now.id === created.id) {
      await chrome.tabs.update(original.id, {active: true});
      restored = true;
    }
  }
  return {tab_id: String(created.id), old_active_tab_restored: restored, foreground_requested: false,
          active_tab_requested: !args.silent, silent: args.silent};
}

// BEGIN GENERATED USTC CAS
async function submitUstcCas(mode, identity, memoryUser, memoryPassword) {
  const inspect = function inspectUstcCas(serviceId) {
  const path = 'https://id.ustc.edu.cn/cas/login';
  const normalPath = value => value.replace(/;jsessionid=[^/]+/ig, '');
  const url = new URL(location.href);
  const stopped = state => ({state, login_verified:false});
  if (url.origin !== 'https://id.ustc.edu.cn' || normalPath(url.pathname) !== '/cas/login' || url.username || url.password)
    return stopped('wrong_login_page');
  const finance = serviceId === 'finance';
  if (!finance && serviceId !== 'owner') return stopped('wrong_login_service');
  let service;
  if (finance) {
    const targets = url.searchParams.getAll('service');
    if (targets.length !== 1) return stopped('wrong_login_service');
    try { service = new URL(targets[0]); } catch (_) { return stopped('wrong_login_service'); }
    if (!['https://cwzh.ustc.edu.cn','http://cwzh.ustc.edu.cn'].includes(service.origin) ||
        !['/WFManager/home2.jsp','/YBX/main.jsp'].includes(normalPath(service.pathname)) || service.username || service.password)
      return stopped('wrong_login_service');
  }
  const visible = element => {
    if (!element?.getClientRects().length) return false;
    if (typeof getComputedStyle !== 'function') return true;
    const style = getComputedStyle(element);
    return style.visibility !== 'hidden' && style.visibility !== 'collapse' && style.display !== 'none';
  };
  const usable = element => visible(element) && !element.disabled && !element.readOnly;
  const base = {path, login_verified:false, service_verified:finance, ...(finance ? {service_host:'cwzh.ustc.edu.cn'} : {})};
  const inputs = [...document.querySelectorAll('input')];
  const challenge = inputs.some(e => visible(e) && (e.autocomplete === 'one-time-code' ||
    /captcha|otp|sms|verification|验证码/i.test([e.name,e.id,e.placeholder].join(' '))));
  if (challenge || [...document.querySelectorAll('.captcha,.geetest_panel,[id*=captcha],[id*=Captcha]')].some(visible))
    return {...base, state:'challenge_required'};
  if ([...document.querySelectorAll('[role=alert],.error,.error-message,.alert-danger')].some(e => visible(e) && e.textContent.trim()))
    return {...base, state:'login_error', login_error_present:true};
  const user = document.getElementById('nameInput');
  const passwords = [...document.querySelectorAll('input[type=password]')].filter(visible);
  const button = document.getElementById('submitBtn');
  const usernameControl = usable(user), passwordControl = passwords.length === 1 && usable(passwords[0]);
  const controls = usernameControl && passwordControl && visible(button);
  const modal = [...document.querySelectorAll('dialog[open],[role=dialog][aria-modal=true]')].find(visible);
  if (modal && !modal.contains(button)) return {...base,state:'owner_interaction_required'};
  const result = {...base, state:controls ? 'login_required' : 'login_controls_not_ready',
    username_control_ready:usernameControl, password_control_ready:passwordControl, controls_ready:controls,
    username_ready:usernameControl && !!user.value, password_ready:passwordControl && !!passwords[0].value,
    login_enabled:visible(button) && !button.disabled && button.getAttribute?.('aria-disabled') !== 'true'};
  if (!finance || !controls) return result;
  // The official page may use a JavaScript button or a native form. An explicit submit target must stay on this CAS request.
  const forms = new Set([user.form,passwords[0].form,button.form].filter(Boolean));
  if (forms.size > 1) return {...result,state:'login_controls_not_ready',controls_ready:false};
  const targets = [...forms].map(form => form.action).filter(Boolean);
  if (button.hasAttribute?.('formaction')) targets.push(button.formAction);
  for (const target of targets) {
    let action;
    try { action = new URL(target, url.href); } catch (_) { return {...base,state:'wrong_login_service'}; }
    const services = action.searchParams.getAll('service');
    if (action.origin !== url.origin || normalPath(action.pathname) !== '/cas/login' || action.username || action.password ||
        services.length > 1 || (services.length === 1 && services[0] !== url.searchParams.get('service')))
      return {...base,state:'wrong_login_service'};
  }
  return result;
};
  const stopped = state => ({state, login_submitted:false});
  const first = inspect('finance');
  if (first.state !== 'login_required') return stopped(first.state);
  const url = location.href, originalDocument = document;
  const user = document.getElementById('nameInput'), button = document.getElementById('submitBtn');
  const visiblePasswords = () => [...document.querySelectorAll('input[type=password]')].filter(e => e.getClientRects().length &&
    (typeof getComputedStyle !== 'function' || !['hidden','collapse'].includes(getComputedStyle(e).visibility)));
  const passwordBox = visiblePasswords()[0];
  const form = button.form, formAction = form?.action;
  const submitted = () => ({state:'login_submitted',login_submitted:true});
  if (globalThis.__ustcCasLoginClicked || globalThis.__ustcCasHttpSubmitted) return submitted();
  let username, password;
  if (mode === 'memory') {
    if (!identity || memoryUser !== identity || (user.value && user.value !== identity)) return stopped('identity_mismatch');
    if (passwordBox.value && passwordBox.value !== memoryPassword) return stopped('credential_required');
    username = memoryUser; password = memoryPassword;
  } else if (mode === 'autofill' && /^[a-f0-9]{64}$/.test(identity)) {
    username = user.value; password = passwordBox.value;
    if (!username || !password) return stopped('credential_required');
    if (!globalThis.crypto?.subtle) return stopped('native_error');
    const bytes = await globalThis.crypto.subtle.digest('SHA-256',new TextEncoder().encode(username));
    const digest = Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2,'0')).join('');
    if (digest !== identity) return stopped('identity_mismatch');
  } else {
    return stopped('identity_mismatch');
  }
  if (!password || password.length > 8192) return stopped('credential_required');

  // Re-read the trusted service and the exact controls after each event: site code can replace either field or ask for MFA.
  function verify(requireUser, requirePassword) {
    if (document !== originalDocument || location.href !== url) return 'wrong_login_page';
    const now = inspect('finance');
    if (now.state !== 'login_required') return now.state;
    if (document.getElementById('nameInput') !== user || document.getElementById('submitBtn') !== button ||
        visiblePasswords()[0] !== passwordBox ||
        button.form !== form || form?.action !== formAction) return 'login_controls_not_ready';
    if ((requireUser || user.value) && user.value !== username) return 'identity_mismatch';
    if ((requirePassword || passwordBox.value) && passwordBox.value !== password) return 'credential_required';
    return null;
  }
  const hydrated = mode === 'autofill';
  let issue = verify(hydrated, hydrated);
  if (issue) return stopped(issue);
  const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value')?.set;
  if (!setValue) return stopped('login_controls_not_ready');
  // Let the school's own form handle validation, encryption, challenges and the final navigation.
  for (const [field,value] of [[user,username],[passwordBox,password]]) {
    setValue.call(field,value);
    for (const kind of ['input','change']) {
      field.dispatchEvent(new Event(kind,{bubbles:true,composed:true}));
      await Promise.resolve();
      issue = verify(true, field === passwordBox || hydrated);
      if (issue) return stopped(issue);
    }
  }
  for (let turn = 0; turn < 32; turn++) {
    issue = verify(true,true);
    if (issue) return stopped(issue);
    if (!button.disabled && button.getAttribute?.('aria-disabled') !== 'true') {
      if (globalThis.__ustcCasLoginClicked) return submitted();
      globalThis.__ustcCasLoginClicked = true;
      button.click();
      return submitted();
    }
    await new Promise(resolve => setTimeout(resolve,50));
  }
  return stopped('login_controls_not_ready');
}
// END GENERATED USTC CAS

async function casLogin(args) {
  if (SYNTHETIC) throw new Error('synthetic_operation_disabled');
  if (typeof args.username !== 'string' || args.username !== args.expected_username || typeof args.password !== 'string' || !args.password || args.password.length > 8192) throw new Error('invalid_auth_request');
  const tab = await target(args.tab_id, 'access', args.expected_window_id ?? null);
  const u = new URL(tab.url);
  if (u.origin !== 'https://id.ustc.edu.cn' || u.pathname.replace(/;jsessionid=[^/]+/ig, '') !== '/cas/login') return {state: 'wrong_login_page', login_submitted: false};
  const values = await chrome.scripting.executeScript({target: {tabId: tab.id}, world: 'MAIN',
    func: submitUstcCas, args: ['memory',args.expected_username,args.username,args.password]});
  if (values.length !== 1 || typeof values[0].result?.state !== 'string') throw new Error('invalid_native_response');
  return values[0].result;
}

async function syntheticSmoke() {
  if (!SYNTHETIC) throw new Error('synthetic_operation_disabled');
  const before = await inventory();
  const modes = [];
  for (const silent of [true, false]) {
    const window = (await inventory()).windows[0];
    const created = await createPage({window_id: window.window_id, active_tab_id: window.active_tab_id, silent}, SYNTHETIC_URL);
    try {
      // 只执行已打包的固定无业务副作用函数，不接收任意地址或脚本。
      let read;
      for (let count = 0; count < 30; count++) {
        read = await chrome.scripting.executeScript({target: {tabId: Number(created.tab_id)}, world: 'MAIN',
          func: source => JSON.parse((0, eval)(source)),
          args: ["JSON.stringify({title:document.title,marker:document.getElementById('fixture')?.textContent})"]});
        if (read[0].result.marker) break;
        await new Promise(resolve => setTimeout(resolve, 50));
      }
      modes.push({silent, read: read[0].result, creation: created, after: await inventory()});
    } finally { await chrome.tabs.remove(Number(created.tab_id)); }
  }
  return {modes, before, after: await inventory(), real_finance_accessed: false};
}

async function dispatch(message) {
  if (!message || message.schema !== 'ustc-native-edge-v1' || !/^[a-f0-9]{32}$/.test(message.id)) throw new Error('invalid_packet');
  if (Date.now() / 1000 > message.expires_at) throw new Error('request_expired');
  const args = message.arguments || {};
  if (args.expected_epoch !== undefined && args.expected_epoch !== message.epoch) throw new Error('tab_namespace_mismatch');
  if (message.operation === 'inventory') return inventory();
  if (message.operation === 'tidy-close-tab') return tidyCloseTab(args);
  if (message.operation === 'create-finance-window') {
    if(SYNTHETIC)throw Error('synthetic_operation_disabled');
    if(Object.keys(args).some(k=>k!=='expected_epoch'))throw Error('invalid_create');
    const before=await chrome.windows.getAll({windowTypes:['normal']});
    if(!before.length)throw Error('no_existing_browser_window');
    const created=await chrome.windows.create({url:ENTRY,type:'normal',focused:false});
    if(created.focused===true)throw Error('background_window_focus_unexpected');
    const tabs=created.tabs||await chrome.tabs.query({windowId:created.id});
    if(tabs.length!==1)throw Error('invalid_native_response');
    return{window_id:String(created.id),tab_id:String(tabs[0].id),window_created:true,window_focus_requested:false,existing_windows:before.map(w=>String(w.id))};
  }
  if (message.operation === 'evaluate') return evaluate(args);
  if (message.operation === 'portal-access') return portalAccess(args);
  if (message.operation === 'portal-open-entry') return portalOpenEntry(args);
  if (message.operation === 'wake-finance-tab') return wakeFinanceTab(args);
  if (message.operation === 'relocate-finance-tab') return relocateFinanceTab(args);
  if (message.operation === 'show-verification') return showVerification(args);
  if (message.operation === 'show-approver-verification') return showVerification(args,true);
  if (message.operation === 'page-read') {
    // Legacy envelope only: one top-level injection, no activation, reload, or retry.
    if (args.activate === true || args.all_frames === true) throw new Error('invalid_evaluate');
    return JSON.stringify({value: await evaluate(args), frame_id: 0, steps: [{step: 'single_background_injection', ok: true}]});
  }
  if (message.operation === 'validate-tab') { const t = await target(args.tab_id, 'access', args.expected_window_id ?? null); return {tab_id: String(t.id), window_id: String(t.windowId), verified: true}; }
  if (message.operation === 'tab-origin') {
    const t = await target(args.tab_id, 'access', args.expected_window_id ?? null); const u = new URL(t.url);
    return {origin: u.origin, pathname: u.pathname.split(';')[0]};
  }
  if (message.operation === 'create-page') return createPage(args);
  if (message.operation === 'cas-login') return casLogin(args);
  if (message.operation === 'smoke') return syntheticSmoke();
  throw new Error('unsupported_operation');
}

function connect() {
  if (port) return;
  const connection = chrome.runtime.connectNative(HOST);
  port = connection;
  connection.onMessage.addListener(message => {
    if (message && RESCUE_OPERATIONS.has(message.operation)) {
      if (message.operation === 'reload') {
        // 自更新：先回包，再让浏览器用磁盘上的新代码重载本扩展；不需要用户点击。
        if (port === connection) connection.postMessage({id: message.id, ok: true, result: {reloading: true}});
        setTimeout(() => { try { chrome.runtime.reload(); } catch (_) {} }, 250);
        return;
      }
      (async () => {
        let reply;
        try { reply = {id: message.id, ok: true, result: await rescueDispatch(message)}; }
        catch (error) { reply = {id: message.id, ok: false, error_code: errorCode(error)}; }
        if (port === connection) connection.postMessage(reply);
      })().catch(() => {});
      return;
    }
    queue = queue.then(async () => {
      let reply;
      try { reply = {id: message.id, ok: true, result: await withDeadline(dispatch(message), OPERATION_DEADLINE_MS)}; }
      catch (error) {
        reply = {id: message.id, ok: false, error_code: errorCode(error)};
        if (SYNTHETIC) reply.synthetic_diagnostic = String(error.message).slice(0, 300);
      }
      if (port === connection) connection.postMessage(reply);
    }).catch(() => {});
  });
  connection.onDisconnect.addListener(() => {
    const reason = chrome.runtime.lastError?.message || 'native host disconnected';
    console.warn('USTC native bridge:', reason);
    if (port === connection) port = null;
  });
  connection.postMessage({type: 'hello', protocol: 1, extension_id: chrome.runtime.id, synthetic_profile: SYNTHETIC, build_sha256: BUILD_SHA});
}
chrome.runtime.onStartup.addListener(connect);
chrome.runtime.onInstalled.addListener(connect);
chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name !== 'native-heartbeat') return;
  if (!port) connect();
  else port.postMessage({type: 'heartbeat'});
});
chrome.alarms.create('native-heartbeat', {periodInMinutes: 0.5});
connect();
