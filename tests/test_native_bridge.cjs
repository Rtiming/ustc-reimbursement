'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../extension/native_bridge.js'), 'utf8');
const ENTRY = 'https://cwzh.ustc.edu.cn/YBX/main.jsp';

function harness(options={}) {
  const state = {active: 10, created: [], updated: [], scripts: [], next: 20};
  const tabs = [
    {id: 10, windowId: 1, url: 'https://private.example/path?secret=do-not-collect', active: true},
    {id: 11, windowId: 1, url: ENTRY+'?ticket=do-not-collect', active: false},
    {id: 12, windowId: 1, url: 'https://id.ustc.edu.cn/cas/login?service=https%3A%2F%2Fcwzh.ustc.edu.cn%2FWFManager%2Fhome2.jsp', active: false},
    {id: 13, windowId: 1, url: 'https://cwzh.ustc.edu.cn.evil.invalid/YBX/main.jsp', active: false},
  ];
  if(options.financeUrl)tabs.find(t=>t.id===11).url=options.financeUrl;
  const event = () => ({addListener() {}});
  const window = () => ({id: 1, type: 'normal', state: 'normal', focused: !!state.focused, tabs: tabs.map(t => ({...t, active: t.id === state.active}))});
  const chrome = {
    runtime: {id: 'fixture', onStartup: event(), onInstalled: event(), connectNative: () => ({onMessage: event(), onDisconnect: event(), postMessage() {}})},
    alarms: {onAlarm: event(), create() {}},
    windows: {getAll: async () => [window()], get: async () => options.isolated?{...window(),tabs:window().tabs.filter(t=>t.id===11)}:window(),update:async(id,args)=>{state.focused=args.focused;state.windowUpdates=[...(state.windowUpdates||[]),{id,...args}];return window();},create:async args=>{state.created.push(args);if(args.tabId){const t=tabs.find(t=>t.id===args.tabId);t.windowId=2;state.frozen=!!options.remainFrozen;return{id:2,focused:false,tabs:[t]};}return{id:2,focused:false,tabs:[{id:30,windowId:2,url:args.url}]};}},
    tabs: {
      query: async filter => filter.active ? window().tabs.filter(t => t.active) : window().tabs,
      get: async id => ({...tabs.find(t => t.id === id),active:id===state.active,...(id===11?{frozen:!!state.frozen,autoDiscardable:state.autoDiscardable!==false}: {})}),
      create: async args => {state.created.push(args); const t = {id: state.next++, windowId: args.windowId, url: args.url}; tabs.push(t); if (args.active) state.active = t.id; return t;},
      update: async (id, args) => {state.updated.push({id, ...args}); if (args.active) state.active = id;if(id===11&&args.active&&!options.hardFrozen)state.frozen=false;if(id===11&&'autoDiscardable'in args)state.autoDiscardable=args.autoDiscardable;},
      remove:async id=>{const at=tabs.findIndex(t=>t.id===id);if(at>=0)tabs.splice(at,1);},
    },
    scripting: {executeScript: async args => {state.scripts.push(args); return [{result: String(args.func).includes('formWF_YBX_1362_t-code')?options.verificationBound===true:'fixture-result'}];}},
  };
  const context = vm.createContext({chrome, URL, console, setTimeout, Date});
  if(options.frozen){state.frozen=true;state.active=11;}
  vm.runInContext(source, context);
  const dispatch = vm.runInContext('dispatch', context);
  const call = (operation, args = {}, expires = Date.now()/1000+10, epoch) => dispatch({schema: 'ustc-native-edge-v1', id: 'a'.repeat(32), operation, arguments: args, expires_at: expires, epoch});
  return {call, state, context};
}

(async () => {
  const a = harness();
  const epoch='f'.repeat(32);
  const observe = async (browser,id) => JSON.parse(await browser.call('portal-access',
    {action:'observe-login',tab_id:id,expected_window_id:'1',expected_epoch:epoch},undefined,epoch));
  const cas=await observe(a,'12');
  assert.equal(cas.state,'owner_login_pending'); assert.equal(cas.login_verified,false);
  assert.equal(a.state.scripts.length,0,'CAS observation reads no fields, including one-time codes');
  const home=harness({financeUrl:'http://cwzh.ustc.edu.cn/WFManager/home2.jsp'});
  assert.equal((await observe(home,'11')).state,'finance_home');assert.deepEqual(home.state.updated,[]);
  const business=harness(); const page={location:new URL(ENTRY),$:{getProjID:()=>'WF_YBX'}};
  business.context.chrome.scripting.executeScript=async ({func})=>[{result:vm.runInNewContext('('+func.toString()+')()',page)}];
  assert.equal((await observe(business,'11')).login_verified,true);
  page.$.getProjID=()=>'OTHER';assert.equal((await observe(business,'11')).state,'finance_loading');
  page.location=new URL('https://unregistered.invalid/private');assert.equal((await observe(business,'11')).login_verified,false);
  assert.deepEqual(business.state.created,[]);assert.deepEqual(business.state.updated,[]);
  const frozenOwner=harness({frozen:true});assert.equal((await observe(frozenOwner,'11')).state,'original_tab_loading');
  assert.deepEqual(frozenOwner.state.updated,[]);assert.deepEqual(frozenOwner.state.created,[]);
  const closing = harness();
  const expired = {tab_id:'12', expected_window_id:'1', expected_epoch:epoch,
    path:'https://id.ustc.edu.cn/cas/login', active:false, frozen:null, discarded:false};
  await assert.rejects(closing.call('tidy-close-tab', expired, undefined, 'e'.repeat(32)), /tab_namespace_mismatch/);
  closing.state.active = 12;
  closing.state.focused = true;
  assert.equal((await closing.call('inventory')).session_tabs.find(t => t.tab_id === '12').foreground, true);
  await assert.rejects(closing.call('tidy-close-tab', {...expired, active:true}, undefined, epoch), /user_selection_changed/);
  closing.state.active = 10;
  assert.equal((await closing.call('tidy-close-tab', expired, undefined, epoch)).closed, true);
  const closedProof = await closing.call('inventory');
  assert(!closedProof.all_tab_ids.includes('12'));
  assert(closedProof.all_tab_ids.includes('10'));
  await assert.rejects(closing.call('tidy-close-tab', {...expired, tab_id:'10'}, undefined, epoch),
    /finance_tab_not_unique_or_wrong_origin/);
  const inventory = await a.call('inventory');
  assert.deepEqual(Array.from(inventory.tabs, x => x.tab_id), ['11', '12']);
  assert.deepEqual(Array.from(inventory.all_tab_ids), ['10','11','12','13']);
  assert.equal(inventory.all_tab_count,4);assert.equal(inventory.tab_inventory_complete,true);
  assert.equal(inventory.tab_inventory_scope,'extension_visible_profile_tabs');assert.equal(inventory.window_inventory_scope,'normal');
  assert(!JSON.stringify(inventory).includes('do-not-collect'));
  assert(!JSON.stringify(inventory).includes('private.example'));
  await a.call('validate-tab', {tab_id: '11'});
  assert.equal(a.state.created.length, 0); assert.equal(a.state.updated.length, 0);
  await assert.rejects(a.call('validate-tab', {tab_id: '13'}), /wrong_origin/);
  await assert.rejects(a.call('evaluate', {tab_id: '13', scope: 'finance', source: 'evil'}), /wrong_origin/);
  assert.equal(a.state.scripts.length, 0);
  assert.equal(await a.call('evaluate', {tab_id: '11', scope: 'finance', source: 'fixture'}), 'fixture-result');
  assert.equal(a.state.scripts[0].target.tabId, 11); assert.equal(a.state.scripts[0].world, 'MAIN');
  assert.equal(a.state.scripts[0].injectImmediately,true);
  const portal=harness({financeUrl:'https://cwzh.ustc.edu.cn/WFManager/home2.jsp'});
  assert.equal(await portal.call('portal-access',{tab_id:'11',expected_window_id:'1',action:'inspect'}),'fixture-result');
  assert.equal(portal.state.scripts[0].args[0],'inspect');assert(!String(portal.state.scripts[0].func).includes('eval('));
  await assert.rejects(portal.call('portal-access',{tab_id:'11',action:'arbitrary'}),/invalid_evaluate/);
  await assert.rejects(a.call('portal-access',{tab_id:'11',action:'enter'}),/invalid_evaluate/);
  const http = harness({financeUrl:'http://cwzh.ustc.edu.cn/WFManager/home2.jsp;jsessionid=fixture?ticket=private'});
  const inspect = JSON.parse(await http.call('portal-access',{tab_id:'11',action:'inspect'}));
  assert.equal(inspect.path,'http://cwzh.ustc.edu.cn/WFManager/home2.jsp');
  await assert.rejects(http.call('portal-access',{tab_id:'11',action:'enter'}),/invalid_evaluate/);
  assert.equal(JSON.parse(await http.call('portal-access',{tab_id:'11',action:'upgrade'})).state,'secure_finance_entry');
  assert.deepEqual(http.state.updated,[{id:11,url:'https://cwzh.ustc.edu.cn/WFManager/home2.jsp'}]);
  assert.equal(http.state.active,10);assert.equal(http.state.scripts.length,0);
  await assert.rejects(a.call('portal-access',{tab_id:'13',action:'upgrade'}),/wrong_origin/);
  await assert.rejects(portal.call('portal-access',{tab_id:'11',action:'upgrade'}),/wrong_origin/);
  const frozen=harness({frozen:true});const woke=await frozen.call('wake-finance-tab',{tab_id:'11',expected_window_id:'1'});
  assert.equal(woke.woken,true);assert.equal(woke.foreground_requested,false);assert.equal(woke.business_replayed,false);assert.equal(frozen.state.scripts.length,0);
  assert.equal(frozen.state.active,11);assert.equal(frozen.state.autoDiscardable,false);
  const legacyUrl = 'https://cwzh.ustc.edu.cn/WF_YB4_6/main.jsp';
  const legacyFrozen = harness({frozen:true,financeUrl:legacyUrl});
  assert.equal(await legacyFrozen.call('evaluate',{tab_id:'11',expected_window_id:'1',scope:'access',source:'fixed access check'}),'fixture-result');
  assert.equal(legacyFrozen.state.frozen,false);
  await assert.rejects(legacyFrozen.call('evaluate',{tab_id:'11',scope:'finance',source:'not a modern page'}),/wrong_origin/);
  const insecureLegacy = harness({frozen:true,financeUrl:legacyUrl.replace('https:','http:')});
  await assert.rejects(insecureLegacy.call('evaluate',{tab_id:'11',scope:'access',source:'fixed access check'}),/wrong_origin/);
  assert.equal(insecureLegacy.state.scripts.length,0);
  const inactive=harness();inactive.state.frozen=true;await assert.rejects(inactive.call('wake-finance-tab',{tab_id:'11',expected_window_id:'1'}),/user_selection_changed/);assert.equal(inactive.state.updated.length,0);
  const hard=harness({frozen:true,hardFrozen:true});await assert.rejects(hard.call('wake-finance-tab',{tab_id:'11',expected_window_id:'1'}),/frozen_tab_not_woken/);
  assert.equal(hard.state.scripts.length,0);
  const isolated=harness({frozen:true,hardFrozen:true,isolated:true});
  const moved=await isolated.call('relocate-finance-tab',{tab_id:'11',expected_window_id:'1'});
  assert.equal(moved.tab_id,'11');assert.equal(moved.window_id,'2');assert.equal(moved.woken,true);
  assert.equal(isolated.state.created[0].tabId,11);assert.equal(isolated.state.created[0].focused,false);
  assert.equal(isolated.state.created[0].url,undefined);assert.equal(isolated.state.scripts.length,0);
  const authUrl='https://id.ustc.edu.cn/cas/login?service=https%3A%2F%2Fcwzh.ustc.edu.cn%2FWFManager%2Fhome2.jsp';
  const auth=harness({frozen:true,hardFrozen:true,isolated:true,financeUrl:authUrl});
  await assert.rejects(auth.call('relocate-finance-tab',{tab_id:'11',expected_window_id:'1'}),/wrong_origin/);
  const authMoved=await auth.call('relocate-finance-tab',{tab_id:'11',expected_window_id:'1',scope:'access'});
  assert.equal(authMoved.woken,true);assert.equal(auth.state.scripts.length,0);assert.equal(auth.state.created[0].url,undefined);
  const other=harness({frozen:true,isolated:true,financeUrl:'https://cwzh.ustc.edu.cn/unrelated.jsp'});
  await assert.rejects(other.call('relocate-finance-tab',{tab_id:'11',expected_window_id:'1',scope:'access'}),/wrong_origin/);
  assert.equal(other.state.created.length,0);
  const stuck=harness({frozen:true,hardFrozen:true,isolated:true,remainFrozen:true});
  const retained=await stuck.call('relocate-finance-tab',{tab_id:'11',expected_window_id:'1'});
  assert.equal(retained.relocated,true);assert.equal(retained.woken,false);assert.equal(retained.window_id,'2');
  await assert.rejects(hard.call('relocate-finance-tab',{tab_id:'11',expected_window_id:'1'}),/not_isolated_frozen/);
  await assert.rejects(isolated.call('relocate-finance-tab',{tab_id:'11',expected_window_id:'1'}),/tab_window_mismatch/);
  const verification=harness({verificationBound:true});const shown=await verification.call('show-verification',{tab_id:'11',expected_window_id:'1',serial:'123',expected_userid:'SYNTH001'});
  assert.equal(shown.shown,true);assert.equal(shown.code_read,false);assert.equal(verification.state.windowUpdates[0].id,1);
  const notVerification=harness();await assert.rejects(notVerification.call('show-verification',{tab_id:'11',expected_window_id:'1',serial:'123',expected_userid:'SYNTH001'}),/verification_page_not_bound/);assert.equal(notVerification.state.windowUpdates,undefined);
  assert.equal(a.state.updated.length, 0);
  const scriptCount=a.state.scripts.length;
  await assert.rejects(a.call('evaluate',{tab_id:'11',scope:'finance',source:'fixture',expected_window_id:'2'}),/tab_window_mismatch/);
  await assert.rejects(a.call('evaluate',{tab_id:'11',scope:'finance',source:'fixture',expected_epoch:'old'},undefined,'new'),/tab_namespace_mismatch/);
  assert.equal(a.state.scripts.length,scriptCount);
  const bound=await a.call('validate-tab',{tab_id:'11',expected_window_id:'1',expected_epoch:'current'},undefined,'current');
  assert.equal(bound.window_id,'1');assert.equal(bound.tab_id,'11');
  const quiet = await a.call('create-page', {window_id: '1', active_tab_id: '10', silent: true, url: 'https://ignored.invalid'});
  assert.equal(a.state.created[0].url, ENTRY); assert.equal(a.state.created[0].active, false);
  assert.equal(quiet.foreground_requested, false); assert.equal(a.state.active, 10);
  const visible = await a.call('create-page', {window_id: '1', active_tab_id: '10', silent: false});
  assert.equal(a.state.created[1].active, true); assert.equal(a.state.active, 10); assert.equal(visible.old_active_tab_restored, true);
  await assert.rejects(a.call('create-page', {window_id: '1', active_tab_id: '10', silent: 'false'}), /invalid_create/);
  await assert.rejects(a.call('create-page', {window_id: '1', active_tab_id: '99', silent: true}), /user_selection_changed/);
  const before = a.state.created.length;
  await assert.rejects(a.call('create-page', {}, 0), /expired/); assert.equal(a.state.created.length, before);
  await assert.rejects(a.call('smoke'), /synthetic_operation_disabled/);
  await assert.rejects(a.call('raw-click'), /unsupported_operation/);
  const separate=harness();const separateWindow=await separate.call('create-finance-window');assert.equal(separateWindow.window_created,true);assert.equal(separate.state.created[0].url,ENTRY);assert.equal(separate.state.created[0].focused,false);assert.equal(separate.state.active,10);
  await assert.rejects(separate.call('create-finance-window',{url:'https://elsewhere.invalid'}),/invalid_create/);

  // D0021：门户只读不导航；入口在同窗口另开后台标签，签发地址不出浏览器。
  const PORTAL='https://cwzh.ustc.edu.cn/WFManager/home2.jsp';
  const YBX={label:'智能报销',project:'YBX',mode:'WINOPEN',entry_path:'/YBX/main2.jsp',query_keys:['context','pId']};
  const CWQ={label:'项目查询',project:'WF_CWQ',mode:'frame',entry_path:'/WF_CWQ/main2.jsp',query_keys:['context','pId','sso']};
  const portalPage=(over={})=>{
    const links=over.links??[{label:'智能报销',href:"javascript:navToPrj('YBX');"},{label:'项目查询',href:"javascript:navToPrj('WF_CWQ');"}];
    const urls=over.urls??{YBX:'WINOPEN/YBX/main2.jsp?context=SIGNED&pId=9',WF_CWQ:'/WF_CWQ/main2.jsp?context=SIGNED&pId=9&sso=1'};
    return {location:new URL(over.href??PORTAL),URL,
      document:{querySelectorAll:()=>links.map(l=>({textContent:l.label,getClientRects:()=>[1],getAttribute:n=>n==='href'?l.href:null})),
        getElementById:id=>urls[id]===undefined?null:{getAttribute:n=>n==='url'?urls[id]:null}},
      window:{jQuery:{UC:{bindData:()=>over.userid??'PB00000000'}}}};
  };
  const openHarness=(page)=>{const h=harness({financeUrl:PORTAL});
    h.context.chrome.scripting.executeScript=async ({func,args})=>{h.state.scripts.push({func,args});
      return [{result:vm.runInNewContext('('+func.toString()+')(...ARGS)',{...page,ARGS:args})}];};return h;};
  const ok=openHarness(portalPage());
  const okRaw=await ok.call('portal-open-entry',{tab_id:'11',expected_window_id:'1',entry:YBX,expected_userid:'PB00000000'});
  const okResult=JSON.parse(okRaw);
  assert.equal(okResult.state,'finance_entry_opened');assert.equal(okResult.portal_tab_id,'11');assert.equal(okResult.portal_preserved,true);
  assert.equal(okResult.portal_navigation_requested,false);assert.equal(okResult.foreground_requested,false);
  assert(!okRaw.includes('SIGNED')&&!okRaw.includes('context='),'signed entry address must stay in the browser');
  assert.equal(ok.state.created.length,1);assert.equal(ok.state.created[0].active,false);assert.equal(ok.state.created[0].windowId,1);
  assert.equal(ok.state.created[0].url,'https://cwzh.ustc.edu.cn/YBX/main2.jsp?context=SIGNED&pId=9');
  assert.equal(okResult.new_tab_id,String(ok.state.next-1));assert.equal(ok.state.active,10,'user selection untouched');
  assert(ok.state.updated.every(u=>u.id!==11),'portal tab itself is never updated');
  assert.deepEqual(ok.state.updated.at(-1),{id:Number(okResult.new_tab_id),autoDiscardable:false});
  const frame=openHarness(portalPage());
  const frameResult=JSON.parse(await frame.call('portal-open-entry',{tab_id:'11',expected_window_id:'1',entry:CWQ}));
  assert.equal(frameResult.state,'finance_entry_opened');assert.equal(frame.state.created[0].url,'https://cwzh.ustc.edu.cn/WF_CWQ/main2.jsp?context=SIGNED&pId=9&sso=1');
  for(const [page,state] of [[portalPage({userid:'OTHER0001'}),'portal_account_mismatch'],
      [portalPage({links:[{label:'智能报销',href:"javascript:navToPrj('YBX');"},{label:'智能报销',href:"javascript:navToPrj('YBX');"}]}),'finance_entry_contract_changed'],
      [portalPage({urls:{YBX:'WINOPEN/YBX/main2.jsp?context=SIGNED'}}),'finance_entry_contract_changed'],
      [portalPage({urls:{YBX:'WINOPEN/OTHER/main2.jsp?context=SIGNED&pId=9'}}),'finance_entry_contract_changed'],
      [portalPage({urls:{YBX:'WINOPEN//evil.invalid/YBX/main2.jsp?context=SIGNED&pId=9'}}),'finance_entry_contract_changed']]){
    const h=openHarness(page);
    const r=JSON.parse(await h.call('portal-open-entry',{tab_id:'11',expected_window_id:'1',entry:YBX,expected_userid:'PB00000000'}));
    assert.equal(r.state,state);assert.equal(r.new_tab_created,false);assert.equal(h.state.created.length,0);assert.equal(h.state.updated.length,0);
  }
  await assert.rejects(openHarness(portalPage()).call('portal-open-entry',{tab_id:'11',entry:{...YBX,entry_path:'/../x'}}),/invalid_evaluate/);
  await assert.rejects(openHarness(portalPage()).call('portal-open-entry',{tab_id:'11',entry:YBX,url:'https://elsewhere.invalid'}),/invalid_evaluate/);
  await assert.rejects(a.call('portal-open-entry',{tab_id:'11',entry:YBX}),/wrong_origin/);
  const httpPortal=harness({financeUrl:'http://cwzh.ustc.edu.cn/WFManager/home2.jsp'});
  await assert.rejects(httpPortal.call('portal-open-entry',{tab_id:'11',entry:YBX}),/wrong_origin/);
  assert.equal(httpPortal.state.created.length,0);
  const oldReadCount=a.state.scripts.length;
  const legacy=JSON.parse(await a.call('page-read',{tab_id:'11',scope:'finance',source:'fixture'}));
  assert.equal(legacy.value,'fixture-result');assert.equal(a.state.scripts.length,oldReadCount+1);
  assert.equal(a.state.scripts.at(-1).target.allFrames,undefined);
  await assert.rejects(a.call('page-read',{tab_id:'11',scope:'finance',source:'fixture',activate:true}),/invalid_evaluate/);
  await assert.rejects(a.call('page-read',{tab_id:'11',scope:'finance',source:'fixture',all_frames:true}),/invalid_evaluate/);
  assert.equal(a.state.scripts.length,oldReadCount+1);
  assert.equal((source.match(/chrome\.windows\.update/g)||[]).length,1);
  assert(source.split('async function showVerification(')[1].split('async function createPage')[0].includes('chrome.windows.update'));
  assert(!source.includes('document.cookie'));
  assert(!source.includes('onMessageExternal'));
  console.log('native bridge contract: fixed origins/tabs, silent switch, no URL override, expired request and production smoke guards passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
