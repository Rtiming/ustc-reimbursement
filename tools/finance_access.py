"""科大财务入口与原生CAS登录；凭据由密码库注入，不写进回执。"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

from ustc_cas import autofill_source as autofill_login_source, inspection_expression
from edge_runtime import browser_lock
from operator_support import stamp
from edge_read_probe import activate_tab
from finance_backend import mac_native_enabled, mac_target, transport_identity, assert_original_transport
from finance_login_resume import bind_owner_challenge

ROOT = Path(__file__).resolve().parents[1]
ENTRY = 'https://cwzh.ustc.edu.cn/WFManager/home2.jsp'
SECURE_PORTAL = """JSON.stringify((()=>{if(location.origin!=='http://cwzh.ustc.edu.cn'||location.pathname.split(';')[0]!=='/WFManager/home2.jsp')throw Error('wrong_origin');location.replace('https://cwzh.ustc.edu.cn/WFManager/home2.jsp');return {state:'secure_finance_entry'};})())"""
ORIGINS = ['https://cwzh.ustc.edu.cn', 'http://cwzh.ustc.edu.cn', 'https://id.ustc.edu.cn']
KNOWN_PATHS = {'/', '/WFManager/home2.jsp', '/YBX/main.jsp', '/YBX/main2.jsp', '/YBX/login.html', '/YBX/logout.jsp'}
LEGACY_PAGE = '/WF_YB4_6/main.jsp'

ERROR_MESSAGES = {
    'bridge_timeout': 'Edge原生桥接超时；仅回读原意图，不重发登录。',
    'tab_missing': '指定Edge标签不存在；先核对原界面回执。',
    'wrong_origin': '指定标签不在允许的财务或统一登录来源，已停止。',
    'edge_not_running': 'Edge未运行；财务回读不会启动应用。',
    'bridge_error': 'Edge原生桥接失败；先只读核对，不重发登录。',
    'bridge_invalid_response': 'Edge原生桥接未返回有效状态；先只读核对。',
    'background_entry_intent_retained': '已有自动开页意图；保留原回执，不重复开页。',
    'background_entry_loading': '已创建的原财务标签仍在加载；保留原开页回执，不重复创建。',
    'native_error': '页面检查或原生登录步骤未完成；不重发登录。',
    'wrong_login_page': '当前页面不是已确认的统一登录页，已停止。',
    'wrong_login_service': '统一登录目标不是已确认的财务入口，已停止。',
    'login_controls_not_ready': '统一登录控件尚未就绪，未继续提交。',
    'invalid_request': '入口请求或原回执不匹配，已停止。',
    'credential_unavailable': '密码库凭据不可用；不猜其他密码。',
    'access_failed': '入口或登录操作未完成，先只读检查原回执；不重发登录。',
    'windows_manual_login_required': 'Windows请在本机Edge正常登录；此桥不落盘或转存登录密码。',
    'background_manual_login_required': 'Mac后台通道尚未接通内存凭据登录；请沿本机正常登录页完成登录后再核对，不把密码写入文件队列。',
    'logout_contract_changed': '智能报销“退出系统”入口与已确认形态不符，未退出。',
    'logout_pending': '已派发退出，页面尚未离开报销主页；保留原回执，只回读不重发。',
}
ERROR_STAGES = {'tabs', 'inspect', 'official_entry', 'login_submit', 'finance_entry',
                'validate_request', 'activate_tab', 'credentials', 'access', 'autofill_submit', 'logout'}


class AccessError(RuntimeError):
    """Only fixed protocol values cross the process/log boundary; never raw stderr."""
    def __init__(self, code, stage):
        self.code = code if isinstance(code, str) and code in ERROR_MESSAGES else 'access_failed'
        self.stage = stage if isinstance(stage, str) and stage in ERROR_STAGES else 'access'
        super().__init__(ERROR_MESSAGES[self.code])

    def record(self):
        return {'ok': False, 'state': 'access_error', 'error_code': self.code,
                'error_stage': self.stage, 'error': str(self), 'system_write': False,
                'automatic_retry': False}


def bridge_run(apple, stage):
    try:
        result = subprocess.run(['/usr/bin/osascript', '-'], input=apple, text=True,
                                capture_output=True, timeout=20)
    except subprocess.TimeoutExpired:
        raise AccessError('bridge_timeout', stage) from None
    except OSError:
        raise AccessError('bridge_error', stage) from None
    if result.returncode:
        # Match only terminal OS codes or our exact sentinel, not source echoed by osascript.
        diagnostic = result.stderr or ''
        if re.search(r'\(-1712\)\s*$', diagnostic):
            code = 'bridge_timeout'
        elif re.search(r'\(-27001\)\s*$', diagnostic):
            code = 'tab_missing'
        elif re.search(r'execution error: EdgeNotRunning(?: \(-?\d+\))?\s*$', diagnostic):
            code = 'edge_not_running'
        else:
            code = 'bridge_error'
        raise AccessError(code, stage) from None
    return result.stdout


def guarded_source(source):
    # Wrong origin is reported before evaluating source. Never return exception text/type.
    known = ['wrong_origin', 'wrong_login_page', 'wrong_login_service', 'login_controls_not_ready']
    return ("(()=>{if(!" + json.dumps(ORIGINS) + ".includes(location.origin))"
            "return JSON.stringify({state:'native_error',error_code:'wrong_origin'});"
            "try{return (" + source + ");}catch(e){const code=" + json.dumps(known) +
            ".includes(e.message)?e.message:'native_error';"
            "return JSON.stringify({state:'native_error',error_code:code});}})()")


def evaluate(tab_id, source, *, stage='inspect'):
    if not re.fullmatch(r'\d+', str(tab_id)):
        raise AccessError('invalid_request', 'validate_request')
    if stage not in ERROR_STAGES:
        raise AccessError('invalid_request', 'validate_request')
    if mac_native_enabled() and stage == 'login_submit':
        raise AccessError('background_manual_login_required', stage)
    if sys.platform == 'win32' and stage == 'login_submit':
        raise AccessError('windows_manual_login_required', stage)
    guarded = guarded_source(source)
    apple = '''if application "Microsoft Edge" is not running then error "EdgeNotRunning"
with timeout of 15 seconds
tell application "Microsoft Edge"
repeat with w in windows
repeat with t in tabs of w
if (id of t as text) is %s then
return execute t javascript %s
end if
end repeat
end repeat
error "Finance tab missing" number -27001
end tell
end timeout''' % (json.dumps(str(tab_id)), json.dumps(guarded, ensure_ascii=False))
    if mac_native_enabled() or sys.platform == 'win32':
        if mac_native_enabled():
            import mac_edge_bridge as native
            target = mac_target()
        else:
            import windows_edge_bridge as native
            target = {}
        portal_actions = {('inspect', SNAPSHOT): 'inspect',
                          ('official_entry', SECURE_PORTAL): 'upgrade'}
        action = portal_actions.get((stage, source))
        try:
            surface = native.tab_origin(tab_id, **target) if action else {}
            if (surface.get('pathname') == '/WFManager/home2.jsp'
                    and surface.get('origin') in {'http://cwzh.ustc.edu.cn', 'https://cwzh.ustc.edu.cn'}):
                raw = native.portal_access(tab_id, action, **target)
            else:
                raw = native.evaluate(guarded, tab_id, access=True, **target)
        except TimeoutError:
            raise AccessError('bridge_timeout', stage) from None
        except RuntimeError:
            raise AccessError('bridge_error', stage) from None
    else:
        raw = bridge_run(apple, stage)
    try:
        result = json.loads(raw)
    except (ValueError, TypeError):
        raise AccessError('bridge_invalid_response', stage) from None
    if not isinstance(result, dict) or not isinstance(result.get('state'), str):
        raise AccessError('bridge_invalid_response', stage)
    if result['state'] == 'native_error':
        code = result.get('error_code')
        if code not in {'wrong_origin', 'wrong_login_page', 'wrong_login_service', 'login_controls_not_ready'}:
            code = 'native_error'
        raise AccessError(code, stage)
    return result


def tabs():
    if mac_native_enabled():
        from mac_edge_bridge import list_tabs
        return list_tabs(access=True)
    if sys.platform == 'win32':
        from windows_edge_bridge import list_tabs
        return list_tabs(access=True)
    apple = '''if application "Microsoft Edge" is not running then return {}
tell application "Microsoft Edge"
set ids to {}
repeat with w in windows
repeat with t in tabs of w
if URL of t starts with "https://cwzh.ustc.edu.cn/" or URL of t starts with "https://id.ustc.edu.cn/cas/login" then
set end of ids to id of t
end if
end repeat
end repeat
return ids
end tell'''
    raw = bridge_run(apple, 'tabs')
    ids = [s.strip() for s in raw.strip().split(',') if s.strip()]
    if any(not re.fullmatch(r'\d+', value) for value in ids):
        raise AccessError('bridge_invalid_response', 'tabs')
    return ids


def tab_origin(tab_id):
    """登录跳转异常时仅读原生标签来源；不执行页面脚本，不记录任意路径或查询凭据。"""
    if not isinstance(tab_id,str) or not re.fullmatch(r'[0-9]+',tab_id):
        raise AccessError('invalid_request','validate_request')
    if mac_native_enabled():
        from mac_edge_bridge import tab_origin as native_origin
        result = native_origin(tab_id, **mac_target())
        return {'tab_id':tab_id,'origin':result['origin'],'allowed_origin':result['origin'] in ORIGINS,
                'known_path':result['pathname'] if result['pathname'] in KNOWN_PATHS else None,
                'page_script_executed':False,'system_write':False}
    if sys.platform == 'win32':
        from windows_edge_bridge import request
        result = request('tab-origin', {'tab_id': tab_id})
        return {'tab_id': tab_id, 'origin': result['origin'], 'allowed_origin': result['origin'] in ORIGINS,
                'known_path': result['pathname'] if result['pathname'] in KNOWN_PATHS else None,
                'page_script_executed': False, 'system_write': False}
    apple='''if application "Microsoft Edge" is not running then error "EdgeNotRunning"
with timeout of 5 seconds
tell application "Microsoft Edge"
repeat with w in windows
repeat with t in tabs of w
if (id of t as text) is TAB_ID then return URL of t
end repeat
end repeat
error "Finance tab missing" number -27001
end tell
end timeout'''.replace('TAB_ID',json.dumps(tab_id))
    raw=bridge_run(apple,'tabs').strip()
    try:
        u=urlsplit(raw)
        origin=u.scheme+'://'+(u.hostname or '')+((':'+str(u.port)) if u.port else '')
    except ValueError:
        raise AccessError('bridge_invalid_response','tabs') from None
    pathname=u.path.split(';')[0] or '/'
    return {'tab_id':tab_id,'origin':origin,'allowed_origin':origin in ORIGINS,
            'known_path':pathname if pathname in KNOWN_PATHS else None,
            'page_script_executed':False,'system_write':False}


def tab_error_surface(tab_id):
    """读取错误页及固定首页入口结构；不读取输入值、SSO参数值或执行导航。"""
    native=tab_origin(tab_id)
    if not native['allowed_origin']:
        return {**native,'error_surface_read':False}
    source=r'''JSON.stringify((()=>{
 if(location.origin==='null')return {origin:location.origin,title:document.title,errorCode:document.querySelector('.error-code')?.innerText||null,errorMessage:document.getElementById('main-message')?.innerText||null,heading:document.querySelector('h1')?.innerText||null};
 const result={origin:location.origin};
 if(location.origin==='https://cwzh.ustc.edu.cn'&&location.pathname==='/YBX/login.html'){
  result.loginShell={title:document.title,text:(document.body?.innerText||'').slice(0,600)};return result;
 }
 if(location.origin!=='https://cwzh.ustc.edu.cn'||location.pathname.replace(/;jsessionid=[^/]+/ig,'')!=='/WFManager/home2.jsp')return result;
 // 仅记录固定入口的结构；href查询参数及内联函数实参可能含登录票据，不落盘。
 const nodes=[...document.querySelectorAll('a,button,[onclick]')].filter(e=>e.getClientRects().length&&e.textContent.trim()==='智能报销');
 const leaf=nodes.filter(e=>!nodes.some(x=>x!==e&&e.contains(x)));
 result.financeEntry={count:leaf.length,candidates:leaf.slice(0,5).map(e=>{
  let route=null;try{const u=new URL(e.getAttribute('href')||'',location.href);if(['https:','http:'].includes(u.protocol))route={origin:u.origin,path:u.pathname.split(';')[0]};}catch(_){}
  const handler=e.getAttribute('onclick')||'',href=e.getAttribute('href')||'';
  const calls=text=>[...text.matchAll(/([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*)\s*\(/g)].map(m=>m[1]).slice(0,10);
  const project=href.match(/^javascript:\s*navToPrj\(\s*['"]([A-Za-z0-9_]{1,64})['"]\s*\)\s*;?$/),container=project?document.getElementById(project[1]):null;
  let nativeRoute=null;const raw=container?.getAttribute('url')||'',mode=raw.startsWith('WINOPEN')?'WINOPEN':raw.startsWith('ERPURL')?'ERPURL':'frame';
  try{const u=new URL(raw.replace(/^(WINOPEN|ERPURL)/,''),location.href);nativeRoute={mode,origin:u.origin,path:u.pathname.split(';')[0],queryKeys:[...u.searchParams.keys()]};}catch(_){}
  return {tag:e.tagName,id:e.id,target:e.getAttribute('target'),route,handlerCalls:calls(handler),javascriptHref:/^javascript:/i.test(href),hrefCalls:calls(href),project:project?.[1]||null,nativeRoute,knownBusinessRoutes:['/YBX/main.jsp','/WFManager/home2.jsp'].filter(p=>href.includes(p))};
 })};
 result.serviceEntries=[...document.querySelectorAll('a')].filter(e=>e.getClientRects().length&&e.textContent.trim()).flatMap(e=>{
  const m=(e.getAttribute('href')||'').match(/^javascript:\s*navToPrj\(\s*['"]([A-Za-z0-9_]{1,64})['"]\s*\)\s*;?$/);if(!m)return[];
  const raw=document.getElementById(m[1])?.getAttribute('url')||'',mode=raw.startsWith('WINOPEN')?'WINOPEN':raw.startsWith('ERPURL')?'ERPURL':'frame';
  let route=null;try{const u=new URL(raw.replace(/^(WINOPEN|ERPURL)/,''),location.href);route={mode,origin:u.origin,path:u.pathname.split(';')[0],queryKeys:[...u.searchParams.keys()]};}catch(_){}
  return[{label:e.textContent.trim().slice(0,80),project:m[1],nativeRoute:route}];
 }).slice(0,80);
 return result;
})())'''
    apple='''if application "Microsoft Edge" is not running then error "EdgeNotRunning"
with timeout of 5 seconds
tell application "Microsoft Edge"
repeat with w in windows
repeat with t in tabs of w
if (id of t as text) is TAB_ID then return execute t javascript SOURCE
end repeat
end repeat
error "Finance tab missing" number -27001
end tell
end timeout'''.replace('TAB_ID',json.dumps(tab_id)).replace('SOURCE',json.dumps(source,ensure_ascii=False))
    if mac_native_enabled():
        from mac_edge_bridge import evaluate as native_evaluate
        data=json.loads(native_evaluate(source, tab_id, access=True, **mac_target()))
    elif sys.platform == 'win32':
        from windows_edge_bridge import evaluate as windows_evaluate
        data=json.loads(windows_evaluate(source, tab_id, access=True))
    else:
        data=json.loads(bridge_run(apple,'inspect'))
    return {**native,'error_surface_read':True,'page_script_executed':True,'document_origin':data.get('origin'),'document_title':data.get('title'),'error_code':data.get('errorCode'),'error_message':data.get('errorMessage'),'heading':data.get('heading'),'finance_entry':data.get('financeEntry'),'service_entries':data.get('serviceEntries'),'login_shell':data.get('loginShell')}



def inspect_legacy_portal(tab_id, expected_userid, request_id, output):
    """Open the fixed finance portal in the supplied work tab and read its module menu."""
    if not mac_native_enabled() or not re.fullmatch(r'[A-Za-z0-9]{2,40}', expected_userid or ''):
        raise AccessError('invalid_request', 'validate_request')
    if output.exists():
        raise ValueError('原门户检查回执已存在，不重复打开')
    navigation = r'''JSON.stringify((()=>{
      if(location.origin!=='https://cwzh.ustc.edu.cn'||location.pathname!=='/YBX/main.jsp')
        return {state:'wrong_page'};
      const $=window.jQuery;
      if($.getProjID()!=='WF_YBX'||$.UC.bindData('#0-userinfo.userid#')!==EXPECTED_USERID)
        return {state:'identity_mismatch'};
      location.assign('https://cwzh.ustc.edu.cn/WFManager/home2.jsp');
      return {state:'portal_navigation_started'};
    })())'''.replace('EXPECTED_USERID', json.dumps(expected_userid))
    receipt = dict(request_id=request_id, tab_id=tab_id, expected_userid=expected_userid,
                   browser_transport=transport_identity(), observed_at_utc=stamp(),
                   state='navigation_intent', ok=False, system_write=False)
    write(output, receipt)
    with browser_lock():
        receipt.update(evaluate(tab_id, navigation, stage='official_entry'))
        write(output, receipt)
        if receipt['state'] != 'portal_navigation_started':
            return receipt
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            origin = tab_origin(tab_id)
            if (origin['origin'], origin['known_path']) == ('https://cwzh.ustc.edu.cn', '/WFManager/home2.jsp'):
                services = tab_error_surface(tab_id).get('service_entries') or []
                if any(row['label'] == '智能报销' and row['project'] == 'YBX' for row in services):
                    legacy = [row for row in services
                              if re.fullmatch(r'不等[候侯]\s*(?:报[账帐销])?', row['label'])]
                    receipt.update(ok=len(legacy) <= 1, state='portal_menu_observed' if len(legacy) <= 1
                                   else 'legacy_entry_ambiguous', legacy_entries=legacy,
                                   transport='official_portal_navigation_and_menu_read')
                    break
            if origin['origin'] == 'https://id.ustc.edu.cn':
                receipt['state'] = 'portal_login_required'
                break
            time.sleep(.25)
        else:
            receipt['state'] = 'portal_menu_unavailable'
    write(output, receipt)
    return receipt


def open_legacy_portal(tab_id, request_id, output, inspection):
    """Follow the single verified legacy entry without exporting its signed URL."""
    if not mac_native_enabled() or output.exists():
        raise AccessError('invalid_request', 'validate_request')
    assert_original_transport(inspection)
    entries = inspection.get('legacy_entries')
    expected_userid = inspection.get('expected_userid')
    if (inspection.get('state') != 'portal_menu_observed' or inspection.get('ok') is not True
            or inspection.get('tab_id') != tab_id or inspection.get('system_write') is not False
            or not isinstance(expected_userid, str) or not re.fullmatch(r'[A-Za-z0-9]{2,40}', expected_userid)
            or not isinstance(entries, list) or len(entries) != 1 or entries[0].get('project') != 'WF_YB4_6'):
        raise AccessError('invalid_request', 'validate_request')
    navigation = r'''JSON.stringify((()=>{
      if(location.origin!=='https://cwzh.ustc.edu.cn'||location.pathname.split(';')[0]!=='/WFManager/home2.jsp')
        return {state:'wrong_page'};
      const entries=[...document.querySelectorAll('a[href]')].filter(a=>
        /^不等[候侯]\s*报[账帐销]$/.test(a.textContent.trim())&&a.getClientRects().length&&
        /^javascript:\s*navToPrj\(\s*['"]WF_YB4_6['"]\s*\)\s*;?$/.test(a.getAttribute('href')));
      const raw=document.getElementById('WF_YB4_6')?.getAttribute('url')||'';
      if(entries.length!==1||!raw.startsWith('WINOPEN'))return {state:'legacy_entry_changed'};
      const target=new URL(raw.slice(7),location.href);
      if(target.origin!==location.origin||target.pathname!=='/WF_YB4_6/main2.jsp'||target.hash||
         [...target.searchParams.keys()].sort().join(',')!=='context,pId'||
         !target.searchParams.get('context')||!target.searchParams.get('pId'))
        return {state:'legacy_entry_changed'};
      location.assign(target.href);
      return {state:'legacy_navigation_started'};
    })())'''
    receipt = dict(request_id=request_id, tab_id=tab_id, expected_userid=expected_userid,
                   source_request_id=inspection['request_id'], browser_transport=transport_identity(),
                   observed_at_utc=stamp(), state='navigation_intent', ok=False, system_write=False)
    write(output, receipt)
    with browser_lock():
        receipt.update(evaluate(tab_id, navigation, stage='official_entry'))
        write(output, receipt)
        if receipt['state'] != 'legacy_navigation_started':
            return receipt
        from mac_edge_bridge import tab_origin as native_origin
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            origin = native_origin(tab_id, **mac_target())
            if (origin['origin'], origin['pathname']) == ('https://cwzh.ustc.edu.cn', LEGACY_PAGE):
                state = inspect_legacy_module(tab_id, expected_userid)
                if state['ok'] or state['state'] == 'identity_mismatch':
                    receipt.update(state, transport='official_signed_entry_navigation')
                    break
            if origin['origin'] == 'https://id.ustc.edu.cn':
                receipt['state'] = 'legacy_login_required'
                break
            time.sleep(.25)
        else:
            receipt['state'] = 'legacy_session_unverified'
    write(output, receipt)
    return receipt


def inspect_legacy_module(tab_id, expected_userid):
    """Verify the loaded legacy page without replaying a launch or reading session values."""
    if not mac_native_enabled() or not re.fullmatch(r'[A-Za-z0-9]{2,40}', expected_userid or ''):
        raise AccessError('invalid_request', 'validate_request')
    source = r'''JSON.stringify((()=>{
      if(location.origin==='https://cwzh.ustc.edu.cn'&&location.pathname==='/WF_YB4_6/login.html')
        return {state:'legacy_login_required',ok:false};
      if(location.origin!=='https://cwzh.ustc.edu.cn'||location.pathname!==LEGACY_PAGE)
        return {state:'wrong_page',ok:false};
      const $=window.jQuery;
      const project=$?.getProjID?.();
      const userid=$?.UC?.bindData?.('#0-userinfo.userid#');
      // The portal tile id and the authenticated project id differ in this system.
      if(project!=='WF_YB4'||!$.UC?.bindData) {
        return {state:document.readyState==='complete'?'legacy_identity_contract_unverified':'legacy_loading',
          ok:false, path:LEGACY_PAGE};
      }
      if(userid!==EXPECTED_USERID) return {state:'identity_mismatch',ok:false};
      const labels = /^(?:国际差旅|因公出国|出国(?:[（(]境[）)]|境)?费用报销|报销大厅（首页）|报销查询|报销单据查询|全部报销单|未完成(?:订单|报销单)?|未提交(?:订单|报销单)?|(?:报销)?草稿|我的待办|暂存(?:订单|报销单)?)$/;
      const menuItems = [...document.querySelectorAll('a,button,[role=menuitem],[onclick],li,td,span')]
        .flatMap(node => {
          const label = node.textContent.replace(/\s+/g,'').trim();
          if (!labels.test(label)) return [];
          const handler = [node.getAttribute('onclick'),node.getAttribute('href')].filter(Boolean).join(' ');
          const calls = [...handler.matchAll(/\b([A-Za-z_$][\w.$]*)\(\s*(['"]?)(\d{1,6})?\2/g)]
            .map(([,name,,number])=>({name,...(number?{number}:{})}));
          return [{label, visible:node.getClientRects().length>0, calls}];
        });
      const menu = [...new Map(menuItems.map(row=>[JSON.stringify(row),row])).values()].slice(0,50);
      const requests = [...new Set(performance.getEntriesByType('resource').flatMap(entry=>{
        const url = new URL(entry.name);
        return url.origin===location.origin && /^\/WF_YB4_6\/[A-Za-z_.]+\.action$/.test(url.pathname)
          ? [url.pathname] : [];
      }))].slice(0,20);
      const page = $.page || {};
      const visibleOverseas = menu.some(row=>row.visible && /出国|境外|国际差旅/.test(row.label));
      const routes=Object.fromEntries([['page',$.page?.options],['F',$.F?.options],['form',$.form?.options],
        ['grid',$.grid?.options]].map(([owner,opts])=>[owner,Object.fromEntries(
          Object.entries(opts??{}).filter(([key,value])=>/def|param/i.test(key)&&typeof value==='string'&&
            /^[A-Za-z_.]+\.action(?:\?type=[A-Z])?$/.test(value)))]));
      return {state:'legacy_session_ready',ok:true,project,overseas_entry_observed:visibleOverseas,
        menu,requests,definition_routes:routes,page_number:/^\d{1,6}$/.test(String(page.currPage))?String(page.currPage):null,path:LEGACY_PAGE};
    })())'''.replace('LEGACY_PAGE', json.dumps(LEGACY_PAGE)).replace('EXPECTED_USERID', json.dumps(expected_userid))
    return dict(evaluate(tab_id, source), system_write=False)


def inspect_legacy_overseas(tab_id, expected_userid):
    """Read the school definition for the observed international travel menu."""
    if not mac_native_enabled() or not re.fullmatch(r'[A-Za-z0-9]{2,40}', expected_userid or ''):
        raise AccessError('invalid_request', 'validate_request')
    source = r'''(async()=>{
      const reply = (state, data={})=>JSON.stringify({state,ok:state==='legacy_overseas_definition_ready',...data});
      const $=window.jQuery;
      const project='WF_YB4';
      const authenticated=()=>location.origin==='https://cwzh.ustc.edu.cn'&&location.pathname===LEGACY_PAGE&&
        $?.getProjID?.()===project&&$.UC?.bindData?.('#0-userinfo.userid#')===EXPECTED_USERID;
      if(location.origin==='https://cwzh.ustc.edu.cn'&&location.pathname==='/WF_YB4_6/login.html')
        return reply('legacy_login_required');
      if(!authenticated()) return reply('legacy_identity_mismatch');
      const route='/WF_YB4_6/loadDefinition.action?type=W';
      const rawRoute=$.page?.options?.pageParamURL;
      if(typeof rawRoute!=='string') return reply('legacy_definition_route_unavailable');
      const observed=new URL(rawRoute,location.href);
      if(observed.href!==location.origin+route) return reply('legacy_definition_route_changed',{
        endpoint:observed.origin===location.origin&&/^\/WF_YB4_6\/[A-Za-z_.]+\.action$/.test(observed.pathname)
          ?observed.pathname:null, definition_type:observed.searchParams.get('type')==='W'?'W':null});
      const windowNo='11338';
      const postDefinition=(url,data)=>new Promise((resolve,reject)=>$.ajax({type:'POST',url,
        data:{projid:project,...data},dataType:'json',async:true,timeout:3600})
        .done(resolve).fail(xhr=>reject(Number(xhr?.status)||0)));
      let d;
      try {
        d=await postDefinition(route,{winno:windowNo});
      } catch (status) {
        return reply('legacy_definition_read_failed',{http_status:Number.isInteger(status)?status:null});
      }
      if(!authenticated()) return reply('legacy_identity_mismatch');
      const funcMap=d?.funcMap;
      const funcs=funcMap&&typeof funcMap==='object'&&!Array.isArray(funcMap)?Object.entries(funcMap):[];
      if(!Array.isArray(d?.wins)||d.wins.length>40||funcs.length===0||funcs.length>80||
         !d.wins.some(w=>String(w.winno)===windowNo))
        return reply('legacy_definition_shape_changed',{window_no:windowNo,evidence:{
          response_type:Array.isArray(d)?'array':typeof d,
          keys:d&&typeof d==='object'?Object.keys(d).filter(k=>/^[A-Za-z][A-Za-z0-9_]{0,30}$/.test(k)).slice(0,25):[],
          wins:Array.isArray(d?.wins)?d.wins.slice(0,30).map(w=>String(w.winno)).filter(n=>/^\d{1,6}$/.test(n)):[],
          function_count:funcs.length,
          json_text:typeof d==='string'&&/^[\s(]*[{[]/.test(d),response_length:typeof d==='string'?d.length:null,
        }});
      const fieldMap = f=>({
        field:f.fieldname??null,label:f.caption??f.label??f.desc??null,type:f.type??f.datatype??null,
        nullable:f.nullable??null,
      });
      const formRoute='loadDefinition.action?type=F';
      if($.F?.options?.formParamURL!==formRoute) return reply('legacy_form_route_changed');
      const schemaWindows = new Map([['11338','11242'],['11339','11244'],['11340','11245'],
        ['11341','11246'],['11342','11247'],['11344','11249'],['11361','11261']]);
      for(const [id,func] of schemaWindows) {
        if(d.wins.filter(w=>String(w.winno)===id&&String(w.funcno)===func&&w.func_type==='F').length!==1)
          return reply('legacy_overseas_window_binding_changed',{window_no:id});
      }
      async function readForm(funcNo) {
        try {
          const native=await postDefinition('/WF_YB4_6/'+formRoute,{funcNo});
          const a=Array.isArray(native)?native:[native];
          if(a.length!==1||String(a[0]?.funcno)!==funcNo||!Array.isArray(a[0]?.formFields))
            return {func_no:funcNo,state:'definition_shape_changed',keys:Object.keys(a[0]??{}).slice(0,22)};
          const f=a[0];
          const schema={func_no:funcNo,state:'definition_read',multiple:f.multiRec??null,fields:f.formFields.map(fieldMap)};
          if(['11244','11245','11246','11247','11249'].includes(funcNo)) {
            schema.form_title=f.title??null;
            if(typeof f.formhtml==='string') {
              const template=document.createElement('template');
              template.innerHTML=f.formhtml;
              template.content.querySelectorAll('style,script,select,textarea').forEach(node=>node.remove());
              const text=template.content.textContent.replace(/\s+/g,'').trim();
              schema.visible_category=/^([\u3400-\u9fff]{2,16})币种#ygcgdtl\.money_type#/.exec(text)?.[1]??null;
            }
          }
          return schema;
        } catch(status) {
          return {func_no:funcNo,state:'definition_read_failed',http_status:Number.isInteger(status)?status:null};
        }
      }
      // The old server can drop requests when all seven definitions arrive at once.
      const definitions=[];
      for(const funcNo of schemaWindows.values()) {
        const value=await readForm(funcNo);
        definitions.push(value);
        if(value.state==='definition_read_failed') break;
      }
      if(!authenticated()) return reply('legacy_identity_mismatch');
      const complete=definitions.length===schemaWindows.size&&definitions.every(r=>r.state==='definition_read');
      const nextButton=d.wins.find(w=>String(w.winno)==='11361')?.func_btns?.find(b=>b.caption==='下一步');
      const describeStep=value=>{
        if(typeof value!=='string') return {type:typeof value,
          keys:value&&typeof value==='object'?Object.keys(value).slice(0,18):[]};
        return {type:'string',
          references:[...new Set([...value.matchAll(/#(-?[A-Za-z0-9_.-]{1,100})#/g)].map(m=>m[1]))]};
      };
      const nextRoute=$.page?.options?.btnEventURL;
      // This is the definition behind the observed "全部报销单" menu, not a bill query.
      const queryWindow='10161';
      let billQuery=null;
      if(complete) {
        billQuery={window_no:queryWindow,state:'definition_read'};
        try {
          const query=await postDefinition(route,{winno:queryWindow});
          const queryPanel=Array.isArray(query?.wins)&&query.wins.find(w=>
            String(w.winno)===queryWindow&&String(w.funcno)===queryWindow&&w.func_type==='Q');
          if(!queryPanel) {
            billQuery.state='definition_shape_changed';
          } else {
            billQuery.title=queryPanel.winname??queryPanel.title??queryPanel.caption??queryPanel.windesc??null;
            const gridRoute='loadDefinition.action?type=Q';
            const gridOptions=$.grid?.options;
            if(gridOptions?.gridParamURL!==gridRoute) {
              billQuery.state='query_definition_route_changed';
            } else {
              const raw=await postDefinition('/WF_YB4_6/'+gridRoute,{funcNo:queryWindow});
              const grid=Array.isArray(raw)&&raw.length===1?raw[0]:raw;
              if(String(grid?.funcno)!==queryWindow) {
                billQuery.state='definition_shape_changed';
              } else {
                billQuery.func_no=queryWindow;
                billQuery.data_routes=Object.fromEntries(Object.entries(gridOptions).filter(([key,value])=>
                  /data|query/i.test(key)&&typeof value==='string'&&/^[A-Za-z_]+\.action$/.test(value)));
              }
            }
          }
        } catch(status) {
          billQuery.state='definition_read_failed';
          billQuery.http_status=Number.isInteger(status)?status:null;
        }
      }
      if(!authenticated()) return reply('legacy_identity_mismatch');
      return reply(complete?'legacy_overseas_definition_ready':'legacy_overseas_definition_incomplete',{
        endpoint:route,project,window_no:windowNo,page_name:d.pageName??null,
        windows:d.wins.map(w=>({window_no:w.winno,title:w.winname??w.title??w.caption??w.windesc??null,
          func_no:w.funcno??null, func_type:w.func_type??null, buttons:(w.func_btns??[]).map(b=>{
            const staticCalls=key=>(String(b[key]??'').match(/\b(?:yb4_[A-Za-z0-9_]+|yb4b_index)\.[A-Za-z0-9_]+(?=\s*\()/g)??[]).slice(0,12);
            return {label:b.caption??null, before_handlers:staticCalls('beforeclick'), after_handlers:staticCalls('afterclick'),
              server_steps:['call_proc','procs','post_check'].filter(key=>b[key]&&
                (!Array.isArray(b[key])||b[key].length>0)),
              acts:Array.isArray(b.acts)?b.acts.map(a=>Object.fromEntries(Object.entries(a)
                .filter(([key,value])=>/win|func/i.test(key)&&/^\d{1,6}$/.test(String(value))))):[],
            };
          })})),
        definitions,definitions_complete:complete,bill_query_definition:billQuery,
        next_stage:nextButton?{
          procedure_steps:Array.isArray(nextButton.procs)?nextButton.procs.slice(0,8).map(describeStep):[],
          validation:describeStep(nextButton.check_func),
          endpoint:typeof nextRoute==='string'&&/^[A-Za-z_]+\.action$/.test(nextRoute)?nextRoute:null,
          payment_windows:typeof nextButton.acts==='string'
            ?[...new Set([...nextButton.acts.matchAll(/:(\d{4,6})(?=$|@)/g)].map(m=>m[1]))]:[],
          creates_order_before_payment:Array.isArray(nextButton.procs)&&nextButton.procs.some(
            p=>typeof p==='string'&&p.startsWith('yb4_zgkjdx_ygcg_save:')),
        }:null,
      });
    })()'''.replace('LEGACY_PAGE', json.dumps(LEGACY_PAGE)).replace('EXPECTED_USERID', json.dumps(expected_userid))
    return dict(evaluate(tab_id, source), system_write=False, transport='native_http_definition_read')


def valid_legacy_lookup_query(action, query):
    if not isinstance(query, str):
        return False
    if action == 'legacy-funding-lookup':
        return re.fullmatch(r'[A-Z0-9]{4,24}', query) is not None
    return re.fullmatch(r'[^\x00-\x1f\x7f]{2,80}', query) is not None and query == query.strip()


def legacy_grid_lookup(tab_id, expected_userid, query, action, *, selection_order=None):
    """Read one of the two fixed, authenticated legacy grids."""
    if (not mac_native_enabled() or not re.fullmatch(r'[A-Za-z0-9]{2,40}', expected_userid or '')
            or not valid_legacy_lookup_query(action, query)):
        raise AccessError('invalid_request', 'validate_request')
    if selection_order is not None and (action != 'legacy-funding-lookup' or not isinstance(selection_order, dict)
            or set(selection_order) != {'order_id','amount'} or not re.fullmatch(r'[1-9]\d{0,31}', selection_order['order_id'])
            or not re.fullmatch(r'\d{1,9}\.\d{2}', selection_order['amount'])):
        raise AccessError('invalid_request','validate_request')
    source = r'''(async()=>{
      const reply=(state,details={})=>JSON.stringify({state,ok:['legacy_orders_read','legacy_funding_read'].includes(state),...details});
      const funding=FUNDING_LOOKUP,query=SEARCH_TEXT,selection=SELECTION_ORDER;
      const $=window.jQuery,project='WF_YB4',funcNo=funding?'11582':'10161',base='/WF_YB4_6/';
      const identity=()=>location.origin==='https://cwzh.ustc.edu.cn'&&location.pathname===LEGACY_PAGE&&
        $?.getProjID?.()===project&&$.UC?.bindData?.('#0-userinfo.userid#')===EXPECTED_USERID;
      if(!identity()) return reply('legacy_identity_mismatch');
      if($.grid?.options?.gridParamURL!=='loadDefinition.action?type=Q'||
         $.grid.options.doQueryURL!=='commonQuery_doQuery.action') return reply('legacy_order_route_changed');
      const post=(url,data)=>new Promise((resolve,reject)=>$.ajax({type:'POST',url,
        data:{projid:project,...data},dataType:'json',async:true,timeout:3600})
        .done(resolve).fail(xhr=>reject(Number(xhr?.status)||0)));
      const context=$.UC.userData;
      if(context?.['0-USERINFO.USERID']!==EXPECTED_USERID) return reply('legacy_identity_mismatch');
      const pageData=(page,rows,values)=>({
        _search:false,nd:Date.now(),page,rows:String(rows),sidx:'',sord:'',
        userData:JSON.stringify(values),itemArr:'',sectionArr:'',
      });
      const queryUrl=base+'commonQuery_doQuery.action?funcno='+funcNo+'&projid='+project;
      try {
        const raw=await post(base+'loadDefinition.action?type=Q',{funcNo});
        const grid=Array.isArray(raw)&&raw.length===1?raw[0]:raw;
        if(!identity()) return reply('legacy_identity_mismatch');
        const columns=Array.isArray(grid?.colModel)?grid.colModel.map(c=>c.name):[];
        const names=funding?{
          funding_code:'a.uni_prj_code',name:'a.activity_name',notice:'a.bx_remark',
          ...(selection ? {selection_id:'a.grant_id'} : {}),
        }:{
          order_id:'bxo.order_id',serial:'bxo.serial_no',summary:'bxo.order_sabstract',
          amount:'bxo.order_amt',status:'bmos.order_status_name',purpose:'ybt.bx_bu_name',
          funding_code:'yta.uni_prj_code',
        };
        if(String(grid?.funcno)!==funcNo||Object.values(names).some(n=>columns.indexOf(n)<0||
           columns.indexOf(n)!==columns.lastIndexOf(n)))
          return reply('legacy_order_definition_changed');
        const slots=Object.fromEntries(Object.entries(names).map(([key,name])=>[key,columns.indexOf(name)]));
        const mapRow=cell=>Object.fromEntries(Object.entries(slots).map(([key,index])=>[key,String(cell[index]??'').trim()]));
        const validRow=item=>Array.isArray(item.cell)&&item.cell.length===columns.length;
        if(funding) {
          if($.INIT?.bindData?.('CW_DEF')!=='USTC'||$.F?.options?.formParamURL!=='loadDefinition.action?type=F')
            return reply('legacy_funding_scope_changed');
          const result=await post(base+'loadDefinition.action?type=F',{funcNo:'11581'});
          const form=Array.isArray(result)&&result.length===1?result[0]:result;
          const controls=Array.isArray(form?.formFields)?form.formFields:[];
          if(String(form?.funcno)!=='11581'||['a.zero_flag','a.valid_flag'].some(key=>
            controls.filter(f=>f.fieldname===key&&f.initdata==='').length!==1))
            return reply('legacy_funding_definition_changed');
          if(!identity()) return reply('legacy_identity_mismatch');
          const search={...context,[project+'$10005-ORDER_SEARCH_PROJ_PARAMS']:
            ['USTC',query,'','',''].join('!PARA!')+'!SEARCH!'};
          if(selection) {
            search[project+'$10005-ORDER_ID']=selection.order_id;
            search[project+'$10005-ORDER_BX_AMT']=selection.amount;
          }
          const data=await post(queryUrl,pageData(1,20,search));
          if(!identity()) return reply('legacy_identity_mismatch');
          if(!Array.isArray(data?.rows)||data.rows.length>=20||!data.rows.every(validRow))
            return reply('legacy_funding_query_incomplete');
          const matches=data.rows.map(item=>mapRow(item.cell)).filter(row=>row.funding_code===query);
          return reply('legacy_funding_read',{found:matches.length===1,match_count:matches.length,matches});
        }
        const size=100,orders=new Set(),matches=[];
        let records=null,totalPages=1;
        for(let page=1;page<=totalPages;page++) {
          const result=await post(queryUrl+'&needcount=true',pageData(page,size,context));
          if(!identity()) return reply('legacy_identity_mismatch');
          const count=Number(result?.records),reportedPage=Number(result?.page);
          if(!Number.isSafeInteger(count)||count<0||count>2000||!Array.isArray(result?.rows)||
             (reportedPage!==page&&!(count===0&&reportedPage===0))||records!==null&&count!==records||
             result.rows.length!==Math.min(size,Math.max(0,count-(page-1)*size)))
            return reply('legacy_order_page_incomplete');
          if(records===null) {
            records=count;
            totalPages=Math.ceil(count/size);
          }
          for(const item of result.rows) {
            if(!validRow(item))
              return reply('legacy_order_row_shape_changed');
            const row=mapRow(item.cell);
            // A draft may have no serial yet. Its school order identifier must still be unique.
            if(!/^\d{1,32}$/.test(row.order_id)||orders.has(row.order_id))
              return reply('legacy_order_identity_incomplete');
            orders.add(row.order_id);
            const matched=/^\d+$/.test(query)?[row.order_id,row.serial].includes(query):row.summary.includes(query);
            if(matched) matches.push(row);
          }
        }
        if(orders.size!==records) return reply('legacy_order_page_incomplete');
        return reply('legacy_orders_read',{records,match_count:matches.length,matches,complete:true,
          scope:'current_account_order_grid_10161'});
      } catch(status) {
        return reply(funding?'legacy_funding_read_failed':'legacy_order_read_failed',
          {http_status:Number.isInteger(status)?status:null});
      }
    })()'''.replace('LEGACY_PAGE', json.dumps(LEGACY_PAGE)).replace(
        'EXPECTED_USERID', json.dumps(expected_userid)).replace(
        'FUNDING_LOOKUP', json.dumps(action == 'legacy-funding-lookup')).replace(
        'SEARCH_TEXT', json.dumps(query, ensure_ascii=False)).replace('SELECTION_ORDER',json.dumps(selection_order))
    return dict(evaluate(tab_id, source), system_write=False, transport='native_http_legacy_grid_query')


SNAPSHOT = r'''JSON.stringify((()=>{
 const pathname=location.pathname.replace(/;jsessionid=[^/]+/ig,'');
 if(location.origin==='https://id.ustc.edu.cn' && pathname==='/cas/login') return __CAS_FORM__;
 const path=location.origin+pathname;
 const financeOrigin=['https://cwzh.ustc.edu.cn','http://cwzh.ustc.edu.cn'].includes(location.origin);
 if((financeOrigin&&pathname==='/YBX/login.html')||
    (location.origin==='https://cwzh.ustc.edu.cn'&&pathname==='/WF_YB4_6/login.html'))
   return {state:'finance_login_entry',path,login_verified:false};
 const business=location.origin==='https://cwzh.ustc.edu.cn'&&pathname==='/YBX/main.jsp';let project=null;
 if(business){
  // AppleScript隔离上下文无法直接读取页面的$，通过主页面只读探针确认业务身份。
  const id='reimbursement-access-'+crypto.randomUUID();const result=document.createElement('script');result.type='application/json';result.id=id;document.head.appendChild(result);
  const run=document.createElement('script');run.textContent='try{document.getElementById('+JSON.stringify(id)+').textContent=JSON.stringify({project:typeof $!=="undefined"&&typeof $.getProjID==="function"?$.getProjID():null});}catch(e){}';
  try{document.head.appendChild(run);project=JSON.parse(result.textContent||'{}').project||null;}finally{run.remove();result.remove();}
 }
 return {state:business?(project==='WF_YBX'?'ready':'finance_loading'):(financeOrigin&&pathname==='/WFManager/home2.jsp'?'finance_home':'finance_unknown_path'),path,login_verified:business&&project==='WF_YBX'};
})())'''.replace('__CAS_FORM__', inspection_expression('finance'))

CAS_CONTRACT_SNAPSHOT = r'''JSON.stringify((()=>{
 if(location.origin!=='https://id.ustc.edu.cn'||location.pathname!=='/cas/login')throw Error('wrong_login_page');
 const route=value=>{try{const u=new URL(value,location.href),path=u.pathname.replace(/;jsessionid=[^/]+/ig,'');
   if(u.origin!==location.origin)return null;
   return {origin:u.origin,path:path==='/cas/login'||/^\/gate\/public\/cas-login-new\/[A-Za-z0-9_.\/-]+\.js$/.test(path)?path:null};
 }catch(_){return null;}};
 return {state:'cas_contract',forms:[...document.forms].map(f=>({id:f.id,method:f.method,action:route(f.action),fields:[...f.elements].map(e=>({tag:e.tagName,id:e.id,name:e.name,type:e.type}))})),
 scripts:[...document.scripts].filter(e=>e.src).map(e=>route(e.src)),
 loaded_scripts:performance.getEntriesByType('resource').filter(e=>e.name.startsWith(location.origin+'/gate/public/cas-login-new/')&&e.name.endsWith('.js')).map(e=>route(e.name)),
 crypto_ready:!!globalThis.CryptoJS?.AES,flow_key_present:!!document.getElementById('login-croypto')?.textContent,
 credential_values_read:false};
})())'''


def cas_contract_snapshot(tab_id):
    """认证适配维护：仅读表单及公开脚本定位，不返回输入值或会话参数。"""
    return evaluate(tab_id, CAS_CONTRACT_SNAPSHOT)

OFFICIAL_ENTRY_NAVIGATION = r'''JSON.stringify((()=>{
 const pathname=location.pathname.replace(/;jsessionid=[^/]+/ig,'');
 const regular=['https://cwzh.ustc.edu.cn','http://cwzh.ustc.edu.cn'].includes(location.origin)&&pathname==='/YBX/login.html';
 const legacy=location.origin==='https://cwzh.ustc.edu.cn'&&pathname==='/WF_YB4_6/login.html';
 if(!regular&&!legacy)throw new Error('wrong_finance_login_entry');
 location.assign('https://cwzh.ustc.edu.cn/WFManager/home2.jsp');
 return {state:'official_finance_entry_opened',login_verified:false};
})())'''


OFFICIAL_PORTAL_FROM_NEW_MAIN = r'''JSON.stringify((()=>{
 if(location.origin!=='https://cwzh.ustc.edu.cn'||location.pathname.split(';')[0]!=='/YBX/main.jsp')
  return {state:'portal_not_current'};
 location.assign('https://cwzh.ustc.edu.cn/WFManager/home2.jsp');
 return {state:'official_finance_entry_opened',login_verified:false};
})())'''


from finance_page_contracts import portal_source

FINANCE_ENTRY = portal_source('智能报销', navigate=True)


# 与页面“退出系统”链接同一目标（onclick: window.location='logout.jsp'），只省去确认框。
LOGOUT = r'''JSON.stringify((()=>{
 const path=location.pathname.replace(/;jsessionid=[^/]+/ig,'');
 if(location.origin!=='https://cwzh.ustc.edu.cn'||!['/YBX/main.jsp','/YBX/main2.jsp'].includes(path))throw new Error('wrong_origin');
 const exits=[...document.querySelectorAll('a[title="退出系统"]')];
 if(exits.length!==1||!/window\.location\s*=\s*'logout\.jsp'/.test(exits[0].getAttribute('onclick')||''))
  return {state:'logout_contract_changed',matches:exits.length};
 location.assign(new URL('logout.jsp',location.href).href);
 return {state:'logout_dispatched'};
})())'''
MAIN_PATHS = {'/YBX/main.jsp', '/YBX/main2.jsp'}
LOGOUT_PAGE = '/YBX/logout.jsp'
# logout.jsp只注销会话并尝试window.close()，不跳转；由官方首页重新进入。
LOGOUT_TO_ENTRY = r'''JSON.stringify((()=>{
 const path=location.pathname.replace(/;jsessionid=[^/]+/ig,'');
 if(location.origin!=='https://cwzh.ustc.edu.cn'||path!=='/YBX/logout.jsp')throw new Error('wrong_origin');
 location.assign('https://cwzh.ustc.edu.cn/WFManager/home2.jsp');
 return {state:'official_finance_entry_opened',login_verified:false};
})())'''


def fresh_session(args):
    """退出智能报销会话后按正式ensure重新登录，取得“当前单据”为空的新会话。

    同一request只派发一次退出；回执已存在时只回读页面去向并接续登录，不再退出。
    重新登录沿既有CAS会话；CAS也失效时由本机自动填充或密码库登录（与ensure相同）。
    """
    import contextlib, io
    tab, out = args.tab_id, args.output
    if out.exists():
        record = json.loads(out.read_text(encoding='utf-8'))
        if record.get('schema') != 'ustc-finance-fresh-session-v1' or record.get('request_id') != args.request_id or record.get('tab_id') != tab:
            raise AccessError('invalid_request', 'validate_request')
        assert_original_transport(record)
    else:
        with browser_lock():
            surface = tab_origin(tab)
        if surface['origin'] != 'https://cwzh.ustc.edu.cn' or surface['known_path'] not in MAIN_PATHS | {LOGOUT_PAGE}:
            raise AccessError('wrong_origin', 'logout')
        record = {'schema': 'ustc-finance-fresh-session-v1', 'request_id': args.request_id, 'tab_id': tab,
                  'case_id': args.case_id, 'browser_transport': transport_identity(), 'started_at_utc': stamp(),
                  'phase': 'logout_intent', 'system_write': False}
        if surface['known_path'] == LOGOUT_PAGE:
            # 该标签已停在注销页：会话已退出，不再派发。
            record['logout_result'] = {'state': 'already_logged_out'}
            record['phase'] = 'logout_dispatched'
            write(out, record)
        else:
            write(out, record)
            with browser_lock():
                record['logout_result'] = evaluate(tab, LOGOUT, stage='logout')
            record['phase'] = 'logout_dispatched' if record['logout_result'].get('state') == 'logout_dispatched' else 'logout_refused'
            write(out, record)
    if record.get('phase') == 'logout_refused' or record.get('logout_result', {}).get('state') not in {None, 'logout_dispatched', 'already_logged_out'}:
        raise AccessError('logout_contract_changed', 'logout')
    # 派发结果未落盘时只看页面去向，不再次退出。
    def wait_for(accept, code):
        deadline = time.monotonic() + 20
        while True:
            with browser_lock():
                current = tab_origin(tab)
            if accept(current):
                return current
            if time.monotonic() >= deadline:
                raise AccessError(code, 'logout')
            time.sleep(.5)
    if not record.get('returned_to_entry'):
        surface = wait_for(lambda c: c['origin'] == 'https://cwzh.ustc.edu.cn' and c['known_path'] == LOGOUT_PAGE, 'logout_pending')
        record.update(phase='logged_out', after_logout={'origin': surface['origin'], 'path': surface['known_path']},
                      logged_out_at_utc=stamp(), returned_to_entry=True)
        write(out, record)
        with browser_lock():
            record['entry_result'] = evaluate(tab, LOGOUT_TO_ENTRY, stage='official_entry')
        write(out, record)
    wait_for(lambda c: c['origin'] == 'https://cwzh.ustc.edu.cn' and c['known_path'] == '/WFManager/home2.jsp'
             or c['origin'] == 'https://id.ustc.edu.cn', 'logout_pending')
    # 标签URL先于文档切换；须页面脚本本身已在新文档运行，否则ensure会读到旧注销页。
    deadline = time.monotonic() + 20
    while True:
        try:
            with browser_lock():
                page = snapshot(tab)
        except AccessError:
            page = {'state': 'navigating'}
        if page.get('state') not in {'finance_unknown_path', 'navigating'}:
            break
        if time.monotonic() >= deadline:
            raise AccessError('logout_pending', 'logout')
        time.sleep(.5)
    record['entry_page_state'] = page.get('state')
    write(out, record)
    relogin = argparse.Namespace(action='ensure', tab_id=tab, request_id=args.request_id + '.relogin',
        output=out.with_name(out.stem + '.relogin.json'), with_credentials=False, session_only=False,
        case_id=args.case_id, allow_credential_login=True, keep_internal_tab=False, foreground=False,
        expected_userid=None, inspection=None, query=None)
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = run(relogin)
    result = json.loads(buffer.getvalue().strip().splitlines()[-1])
    record.update(phase='relogin_ready' if result.get('state') == 'ready' else 'relogin_incomplete',
                  relogin_receipt=str(relogin.output), relogin_state=result.get('state'),
                  finance_tab_id=result.get('tab_id'), finished_at_utc=stamp())
    write(out, record)
    result.update(fresh_session=True, logged_out_tab_id=tab, fresh_session_receipt=str(out))
    print(json.dumps(result, ensure_ascii=False))
    return code


def snapshot(tab_id):
    return evaluate(tab_id, SNAPSHOT)


def login_source(username, password, submit=True):
    # AppleEvent consumes a synchronous result. The supported native bridges use the shared asynchronous button adapter.
    return r'''JSON.stringify((()=>{
 const check=()=>__CAS_FORM__, options=__INPUT__;
 const guard=()=>{const s=check();if(['wrong_login_page','wrong_login_service','login_controls_not_ready'].includes(s.state))throw Error(s.state);
   return s.state==='login_required'?null:{state:s.state,login_submitted:false};};
 let stop=guard();if(stop)return stop;
 const user=document.getElementById('nameInput'), fields=()=>[...document.querySelectorAll('input[type=password]')].filter(e=>e.getClientRects().length);
 const passwordBox=fields()[0], button=document.getElementById('submitBtn');
 if(options.username&&user.value&&user.value!==options.username)return {state:'identity_mismatch',login_submitted:false};
 for(const [element,value] of [[user,options.username],[passwordBox,options.password]]){
  if(!value)continue;
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(element,value);
  for(const kind of ['input','change']){
   element.dispatchEvent(new Event(kind,{bubbles:true,composed:true}));
   stop=guard();if(stop)return stop;
   if(document.getElementById('nameInput')!==user||document.getElementById('submitBtn')!==button||fields()[0]!==passwordBox)
    throw Error('login_controls_not_ready');
   if(options.username&&user.value!==options.username)return {state:'identity_mismatch',login_submitted:false};
  }
 }
 if(!user.value||!passwordBox.value||(options.password&&passwordBox.value!==options.password))return {state:'credential_required',login_submitted:false};
 if(!options.submit)return {state:'credentials_prepared',password_ready:true,login_submitted:false};
 if(globalThis.__reimbursementLoginSubmitted||globalThis.__ustcCasLoginClicked)return {state:'login_pending',login_submitted:true,reused:true};
 if(!check().login_enabled)throw Error('login_controls_not_ready');
 globalThis.__ustcCasLoginClicked=true;button.click();return {state:'login_submitted',login_submitted:true};
})())'''.replace('__CAS_FORM__',inspection_expression('finance')).replace('__INPUT__',json.dumps({
        'username':username, 'password':password, 'submit':submit}))


def use_autofill(case_id, request_id, tab_id, output, expected_username):
    """一项受限CAS意图只派发一次；超时只读原结果，绝不自动重放。"""
    from windows_edge_bridge import atomic_private
    output = Path(output)
    identity = transport_identity()
    if output.exists():
        prior = json.loads(output.read_text(encoding='utf-8'))
        if any(prior.get(k) != v for k, v in {'case_id':case_id,'request_id':request_id,'tab_id':str(tab_id),'browser_transport':identity}.items()):
            raise ValueError('autofill_intent_mismatch')
        return {**prior, 'reused_existing_auth_intent':True}
    source = autofill_login_source(expected_username)
    base = {'schema':'ustc-cas-autofill-v1','case_id':case_id,'request_id':request_id,'tab_id':str(tab_id),
            'browser_transport':identity,'phase':'dispatch_intent','login_submitted':None,
            'credential_values_persisted':False,'system_write':False}
    atomic_private(output, base, exclusive=True)
    try:
        with browser_lock():
            value = evaluate(tab_id, source, stage='autofill_submit')
        allowed = {'login_submitted','challenge_required','login_error','wrong_login_page','wrong_login_service',
                   'identity_mismatch','login_controls_not_ready','credential_required','owner_interaction_required','native_error'}
        if value.get('state') not in allowed or type(value.get('login_submitted')) is not bool:
            raise ValueError('invalid_autofill_response')
        result = {**base, 'phase':'completed', 'state':value['state'], 'login_submitted':value['login_submitted']}
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired):
        result = {**base, 'phase':'dispatch_unknown', 'state':'auth_result_unknown'}
    atomic_private(output, result)
    return result


def write(path, record):
    if sys.platform == 'win32':
        from windows_edge_bridge import atomic_private
        atomic_private(path, record)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2) + '\n')
    temporary.chmod(0o600)
    temporary.replace(path)


def open_portal_entry_native(tab_id, expected_userid=None):
    """原生桥：门户标签不导航，扩展核对入口后同窗口另开后台标签（D0021）。"""
    from finance_portal_entry import open_entry
    try:
        if mac_native_enabled():
            import mac_edge_bridge as native
            binding = mac_target()
        else:
            import windows_edge_bridge as native
            snapshot_ = native.inventory()
            row = next((t for t in snapshot_.get('session_tabs', snapshot_['tabs']) if t['tab_id'] == str(tab_id)), None)
            if row is None:
                raise AccessError('tab_missing', 'finance_entry')
            binding = {'expected_window_id': row['window_id'], 'expected_epoch': native.status()['epoch']}
        return open_entry(native, tab_id, '智能报销', expected_userid=expected_userid, binding=binding)
    except TimeoutError:
        raise AccessError('bridge_timeout', 'finance_entry') from None
    except AccessError:
        raise
    except RuntimeError:
        raise AccessError('bridge_error', 'finance_entry') from None
    except ValueError:
        raise AccessError('bridge_invalid_response', 'finance_entry') from None


def ensure(tab_id, request_id, output, username='', password='', timeout=35, foreground=False, session_only=False, wait_for_submitted_login=False, prefer_portal=False):
    if prefer_portal and not session_only:
        raise ValueError('新入口仅在复用会话阶段经门户重进')
    if type(session_only) is not bool or (session_only and (username or password)):
        raise ValueError('session_only不得同时携带账号或密码')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', request_id):
        raise ValueError('登录须使用稳定request_id')
    prior = json.loads(output.read_text()) if output.exists() else None
    if prior:
        assert_original_transport(prior)
    if prior and (prior['request_id'] != request_id or str(prior['tab_id']) != str(tab_id)):
        raise ValueError('登录回执与request_id/标签不一致')
    if prior and (prior.get('session_only', False) != session_only
                  or prior.get('prefer_portal', False) != prefer_portal):
        raise ValueError('同一登录请求的session_only模式不可改变')
    record = prior or {'request_id': request_id, 'tab_id': str(tab_id), 'browser_transport':transport_identity(), 'started_at_utc': stamp(), 'login_submitted': False, 'session_only': session_only}
    if prefer_portal:
        record['prefer_portal'] = True
    if session_only:
        record['credential_accessed'] = False
    deadline = time.monotonic() + timeout
    navigated = record.get('finance_entry_opened', False)
    original_tabs = set(record['entry_tabs_before'] if 'entry_tabs_before' in record else tabs())
    first_observation = prior is None
    while True:
        s = snapshot(tab_id)
        if first_observation:
            # 请求开始时就已是门户页：这是现有门户，不归本次请求所有，只能另开标签进入。
            record['started_on_portal'] = s['state'] == 'finance_home'
            first_observation = False
        if navigated and s['state'] == 'finance_home':
            fresh = [id_ for id_ in tabs() if id_ not in original_tabs]
            observed = [(id_, snapshot(id_)) for id_ in fresh]
            record['entry_tab_observations'] = [{'tab_id': id_, 'state': value['state'],
                'login_verified': value.get('login_verified') is True} for id_, value in observed]
            ready = [(id_, value) for id_, value in observed if value['state'] == 'ready']
            if len(ready) == 1:
                record.update(observed_at_utc=stamp(), result=ready[0][1], finance_tab_id=ready[0][0])
                write(output, record)
                return dict(record['result'], tab_id=ready[0][0], output=str(output), system_write=False)
            if len(ready) > 1:
                write(output, record)
                return {'state': 'select_finance_tab', 'tab_ids': [x[0] for x in ready], 'system_write': False}
            rejected = [(id_, value) for id_, value in observed if value['state'] == 'finance_login_entry']
            if len(observed) == 1 and len(rejected) == 1:
                # 新标签已明确退回登录壳；保留原入口意图，不能再点击首页形成开页循环。
                result = dict(state='finance_entry_rejected', tab_id=str(tab_id),
                    entry_tab_id=rejected[0][0], entry_tab_state='finance_login_entry',
                    login_verified=False, output=str(output), system_write=False)
                record.update(observed_at_utc=stamp(), result=result)
                write(output, record)
                return result
        if session_only and s['state'] in {'challenge_required', 'owner_interaction_required'}:
            s = bind_owner_challenge(tab_id,s)
        record.update(observed_at_utc=stamp(), result=s)
        write(output, record)
        if s['state'] == 'ready':
            if not prefer_portal or navigated:
                return dict(s, tab_id=str(tab_id), output=str(output), system_write=False)
            if not record.get('new_main_portal_requested'):
                record['new_main_portal_requested'] = True
                write(output, record)
                record['new_main_portal_result'] = evaluate(tab_id, OFFICIAL_PORTAL_FROM_NEW_MAIN,
                                                            stage='official_entry')
                write(output, record)
            if time.monotonic() >= deadline:
                return dict(s, state='finance_entry_pending', tab_id=str(tab_id), output=str(output),
                            login_verified=False, system_write=False)
            time.sleep(.5)
            continue
        if s['state'] in {'challenge_required', 'login_error', 'wrong_login_page', 'wrong_login_service', 'owner_interaction_required', 'finance_unknown_path'}:
            return dict(s, tab_id=str(tab_id), output=str(output), system_write=False)
        if s['state'] == 'finance_login_entry' and not record.get('official_entry_navigation_attempted'):
            # 新 main.jsp 会落到本地登录壳；仅通过已确认官方入口进入既有 CAS。
            # 先落意图，传输未知后同 request 只回读，不再次跳转或提交登录。
            record['official_entry_navigation_attempted'] = True
            write(output, record)
            record['official_entry_navigation_result'] = evaluate(tab_id, OFFICIAL_ENTRY_NAVIGATION, stage='official_entry')
            write(output, record)
        elif s['state'] == 'login_required' and not record['login_submitted']:
            if s['service_host'] != 'cwzh.ustc.edu.cn':
                raise ValueError('CAS登录目标不是财务系统，停止')
            if session_only:
                record.update(session_only=True, credential_accessed=False)
                write(output, record)
                if wait_for_submitted_login:
                    if time.monotonic()>=deadline:return dict(s,state='login_pending',tab_id=str(tab_id),output=str(output),system_write=False)
                    time.sleep(.5)
                    continue
                return dict(s, state='owner_login_required', tab_id=str(tab_id), output=str(output),
                            session_only=True, credential_accessed=False, login_submitted=False, system_write=False)
            if not (s['password_ready'] or password) or not (s['username_ready'] or username):
                return dict(s, state='credential_required', tab_id=str(tab_id), output=str(output), system_write=False)
            # 先留尝试标记。超时后同意图只回读；不重复点击造成账号锁定。
            record['login_submitted'] = True
            write(output, record)
            result = evaluate(tab_id, login_source(username, password), stage='login_submit')
            record['login_result'] = result
            write(output, record)
        elif s['state'] == 'finance_home' and not navigated:
            if s['path'].startswith('http://'):
                if not record.get('https_portal_requested'):
                    record['https_portal_requested'] = True
                    write(output, record)
                    record['https_portal_result'] = evaluate(tab_id, SECURE_PORTAL, stage='official_entry')
                    write(output, record)
                if time.monotonic() >= deadline:
                    return dict(s, state='finance_portal_upgrade_pending', tab_id=str(tab_id), output=str(output), system_write=False)
                time.sleep(.5)
                continue
            original_tabs = set(tabs())
            record['entry_tabs_before'] = sorted(original_tabs)
            native_bridge = mac_native_enabled() or sys.platform == 'win32'
            existing_portal = record.get('started_on_portal') is True
            if existing_portal and not native_bridge:
                # 旧AppleEvent通道不能另开标签；原有门户页不能被导航掉（D0021）。
                return dict(s, state='portal_entry_needs_native_bridge', tab_id=str(tab_id), output=str(output),
                            next='用原生桥（--bind-live）对门户标签办理，入口会另开标签', system_write=False)
            record['finance_entry_opened'] = True
            write(output, record)
            if existing_portal:
                # 请求开始前就在的门户是恢复锚点：入口另开后台标签，门户不动（D0021）。
                result = open_portal_entry_native(tab_id)
            else:
                # 工具自己开的标签在登录途中经过门户：照原路在本标签进入，回执标签不变。
                result = evaluate(tab_id, FINANCE_ENTRY, stage='finance_entry')
            record['finance_entry_result'] = result
            write(output, record)
            navigated = True
            if result['state'] != 'finance_entry_opened':
                return dict(s, state=result['state'], tab_id=str(tab_id), output=str(output), system_write=False)
        if time.monotonic() >= deadline:
            if s['state'] == 'login_controls_not_ready' and not (wait_for_submitted_login or record['login_submitted']):
                return dict(s, tab_id=str(tab_id), output=str(output), system_write=False)
            return dict(s, state='finance_entry_pending' if navigated and s['state']=='finance_home' else 'login_pending',
                        tab_id=str(tab_id), output=str(output), system_write=False)
        time.sleep(.5)


def follow_native_login(tab, args, auth, auth_output):
    """Follow an existing native intent in its original browser, without another credential dispatch."""
    with browser_lock():
        if auth.get('state') in {'login_submitted', 'session_reused'}:
            current = ensure(tab, args.request_id, args.output.with_name(args.output.stem + '.after-auth.json'),
                             session_only=True, wait_for_submitted_login=auth.get('login_submitted') is True)
        else:
            current = bind_owner_challenge(tab,snapshot(tab))
    saved = json.loads(args.output.read_text(encoding='utf-8'))
    saved.update(case_id=auth.get('case_id') or args.case_id, credential_use_receipt=str(auth_output),
                 credential_use_result=auth, result=current)
    write(args.output, saved)
    return {**current, 'tab_id':current.get('tab_id',tab), 'output':str(args.output), 'system_write':False,
            'credential_login_state':auth.get('state'), 'login_submitted':auth.get('login_submitted'),
            'credential_source':'browser_autofill' if auth.get('schema') == 'ustc-cas-autofill-v1' else 'credential_service',
            'vault_credential_accessed':auth.get('credential_accessed'),
            'credential_values_persisted':False, 'credential_use_receipt':str(auth_output)}


def prior_submitted_login(tab, args):
    # Read the original private receipt even if the worker stopped before updating the main record.
    if not args.output.exists():
        return None
    for suffix in ('.auth.json', '.autofill.json'):
        path = args.output.with_name(args.output.stem + suffix)
        if not path.exists():
            continue
        auth = json.loads(path.read_text(encoding='utf-8'))
        if auth.get('state') != 'login_submitted' or auth.get('login_submitted') is not True:
            continue
        original = json.loads(args.output.read_text(encoding='utf-8'))
        assert_original_transport(original)
        if original.get('request_id') != args.request_id or str(original.get('tab_id')) != str(tab):
            raise ValueError('auth_intent_mismatch')
        if (auth.get('request_id') != args.request_id or str(auth.get('tab_id')) != str(tab)
                or args.case_id and auth.get('case_id') != args.case_id):
            raise ValueError('auth_intent_mismatch')
        assert_original_transport(auth)
        return auth, path
    return None


def run(args):
    if (os.environ.get('REIMBURSEMENT_REGISTERED_ACCOUNT')=='1'
            and (mac_native_enabled() or sys.platform=='win32')):
        from finance_account import AccountContext, inspect_sessions
        userid=os.environ['REIMBURSEMENT_EXPECTED_USERID']
        workspace=Path(os.environ.get('REIMBURSEMENT_ACCOUNT_WORKSPACE',ROOT))
        from finance_account import raw_case_account
        account=raw_case_account(workspace,args.case_id) if args.case_id else None
        inventory=inspect_sessions(workspace,account or AccountContext(userid,userid),verify_backend=True)
        tab=inventory['selected_tab_id']
        explicit=None
        if args.tab_id:
            explicit=next((row for row in inventory['tabs'] if row['tab_id']==args.tab_id),None)
            if explicit and explicit['page_type']=='finance':
                tab=args.tab_id if explicit['reusable'] and explicit['userid']==userid else None
            else:
                tab=None
        if not args.tab_id or explicit and explicit['page_type']=='finance':
            result={'ok':bool(tab),'state':'ready' if tab else 'select_finance_tab','tab_id':tab,
                    'verified_userid':userid if tab else None,'login_verified':bool(tab),
                    'session_reused':bool(tab),'login_submitted':False,'system_write':False}
            if args.output:
                if args.output.exists():raise ValueError('原会话核对回执已存在')
                write(args.output,{'request_id':args.request_id,'observed_at_utc':stamp(),'result':result})
            print(json.dumps(result,ensure_ascii=False))
            return 0 if tab else 2
    ids = tabs()
    if not ids and args.action == 'ensure' and not args.tab_id and not (args.output and args.output.exists()):
        if mac_native_enabled():
            if not args.output or not args.request_id:
                raise ValueError('自动开页须有原请求编号及私有回执')
            from finance_backend import mac_target
            from mac_edge_bridge import reopen_page
            from windows_edge_bridge import atomic_private
            intent=args.output.with_name(args.output.stem+'.open-entry.json')
            if intent.exists():raise AccessError('background_entry_intent_retained','access')
            record={'schema':'ustc-mac-auto-entry-v1','request_id':args.request_id,'phase':'open_intent',
                    'window_id':mac_target()['expected_window_id'],'system_write':False}
            atomic_private(intent,record,exclusive=True)
            with browser_lock():
                opened=reopen_page(window_id=record['window_id'])
            args.tab_id=str(opened['new_tab_id']);ids=[args.tab_id]
            atomic_private(intent,{**record,'phase':'opened','tab_id':args.tab_id,'receipt':opened})
            # 创建回执早于导航完成；只盘点原标签的来源和加载状态，不能立刻注入页面。
            from mac_edge_bridge import inventory
            deadline=time.monotonic()+15
            while True:
                entries=[t for t in inventory().get('tabs',[]) if t.get('tab_id')==args.tab_id
                         and t.get('window_id')==record['window_id']]
                if len(entries)==1 and entries[0].get('loading') is False:break
                if time.monotonic()>=deadline:raise AccessError('background_entry_loading','access')
                time.sleep(.25)
        elif sys.platform == 'win32':
            raise AccessError('windows_manual_login_required', 'access')
        else:
            # 默认后台打开入口，避免登录/续办把系统焦点和输入法切到Edge。
            subprocess.run(['open', '-g', '-a', 'Microsoft Edge', ENTRY], check=True)
            for _ in range(20):
                ids = tabs()
                if ids:
                    break
                time.sleep(.2)
    tab = args.tab_id or (ids[0] if len(ids) == 1 else None)
    if tab is None:
        print(json.dumps({'ok': False, 'state': 'select_finance_tab', 'tab_ids': ids, 'system_write': False}))
        return 2
    # An explicit ID is probed directly: the filtered finance list cannot distinguish
    # a disappeared tab from an existing tab whose origin changed. This probe is read-only.
    args.tab_id = tab
    if args.action == 'check':
        with browser_lock():
            result = dict(snapshot(tab), tab_id=tab, system_write=False)
        if args.output:
            if args.output.exists(): raise ValueError('只读登录回执已存在，保留原回执')
            write(args.output, {'request_id': args.request_id, 'observed_at_utc': stamp(), 'result': result})
    else:
        if not args.request_id or not args.output:
            raise ValueError('ensure须提供request-id及私有回执output')
        if getattr(args, 'session_only', False) or sys.platform == 'win32' or mac_native_enabled():
            # 在读取账号配置、密码库引用或凭据环境变量之前结束这一独立路径。
            if args.with_credentials:
                raise AccessError('background_manual_login_required' if mac_native_enabled() else 'windows_manual_login_required', 'access')
            prior = prior_submitted_login(tab, args) if sys.platform == 'win32' or mac_native_enabled() else None
            if prior:
                result = follow_native_login(tab, args, *prior)
            else:
                with browser_lock():
                    result = ensure(tab, args.request_id, args.output, session_only=True,
                                    **({'prefer_portal': True} if getattr(args,'fixed_portal',False) else {}))
            if (not prior and (sys.platform=='win32' or mac_native_enabled()) and result['state']=='owner_login_required' and
                not getattr(args,'session_only',False) and getattr(args,'allow_credential_login',False)):
                from finance_auth import use_credentials
                auth_output=args.output.with_name(args.output.stem+'.auth.json')
                autofill_output=args.output.with_name(args.output.stem+'.autofill.json')
                if autofill_output.exists():
                    # 自动填充原意图可能已派发，状态不明时不得切换密码库重试。
                    from finance_auth import configuration
                    conf,_=configuration(args.case_id)
                    auth=use_autofill(args.case_id,args.request_id,tab,autofill_output,conf['username'])
                    auth_output=autofill_output
                elif auth_output.exists():
                    # 已有密码库意图可能已派发，只能读取原结果，不能改走另一登录路径。
                    auth=use_credentials(args.case_id,args.request_id,tab,auth_output)
                elif (not getattr(args,'credential_reference_only',False) and result.get('username_ready')
                      and result.get('password_ready')):
                    from finance_auth import configuration
                    conf,_=configuration(args.case_id)
                    auth=use_autofill(args.case_id,args.request_id,tab,autofill_output,conf['username'])
                    auth_output=autofill_output
                else:
                    auth=use_credentials(args.case_id,args.request_id,tab,auth_output)
                result = follow_native_login(tab, args, auth, auth_output)
            print(json.dumps(dict(ok=result['state']=='ready', **result), ensure_ascii=False))
            return 0 if result['state']=='ready' else 2
        from finance_account import access_settings
        workspace=Path(os.environ.get('REIMBURSEMENT_ACCOUNT_WORKSPACE',ROOT))
        with browser_lock():
            current = snapshot(tab)
        try:
            activate_tab(tab, foreground=args.foreground)
        except subprocess.TimeoutExpired:
            raise AccessError('bridge_timeout', 'activate_tab') from None
        except (ValueError, RuntimeError, OSError):
            raise AccessError('bridge_error', 'activate_tab') from None
        if current['state'] == 'ready':
            with browser_lock():
                ready = ensure(tab, args.request_id, args.output, foreground=args.foreground)
            print(json.dumps(dict(ok=ready['state']=='ready', **ready), ensure_ascii=False))
            return 0
        if not args.with_credentials:
            # 先沿当前登录壳/已有CAS会话继续；只有确实缺凭据才访问密码库。
            # 子进程复用此处落盘的导航与登录意图，不重复导航或提交。
            with browser_lock():
                observed = ensure(tab, args.request_id, args.output, foreground=args.foreground)
            if observed['state'] != 'credential_required':
                print(json.dumps(dict(ok=observed['state']=='ready', **observed), ensure_ascii=False))
                return 0 if observed['state']=='ready' else 2
        conf=access_settings(workspace,args.case_id)
        if conf.get('credential_reference') and not args.with_credentials:
            from credential_provider import invocation
            credential_command,credential_environment = invocation(conf)
            use = {'bindings': {name: {'reference': conf['credential_reference'], 'field': field} for name, field in [('FINANCE_CAS_USERNAME', 'username'), ('FINANCE_CAS_PASSWORD', 'password')]},
                   'argv': [sys.executable, str(Path(__file__).resolve()), 'ensure', '--tab-id', tab, '--request-id', args.request_id, '--output', str(args.output.resolve()), '--with-credentials', *(['--foreground'] if args.foreground else [])], 'timeout': 55}
            try:
                child = subprocess.run(credential_command, input=json.dumps(use), text=True, capture_output=True, env=credential_environment, timeout=60)
                wrapped = json.loads(child.stdout)
            except (subprocess.TimeoutExpired, ValueError, OSError):
                raise AccessError('credential_unavailable', 'credentials') from None
            if child.returncode or not isinstance(wrapped, dict) or not wrapped.get('ok'):
                raise AccessError('credential_unavailable', 'credentials')
            r = wrapped.get('result')
            if not isinstance(r, dict) or type(r.get('returncode')) is not int or not isinstance(r.get('stdout'), str):
                raise AccessError('credential_unavailable', 'credentials')
            if r['returncode']:
                # The child may have a precise bridge failure; propagate only allowlisted
                # codes/stages, never its stdout/stderr (which are credential-adjacent).
                try:
                    failure = json.loads(r['stdout'])
                except (ValueError, TypeError):
                    failure = {}
                if isinstance(failure, dict) and failure.get('state') == 'access_error':
                    raise AccessError(failure.get('error_code'), failure.get('error_stage'))
                if isinstance(failure, dict) and failure.get('state') in {
                        'login_pending','challenge_required','login_error','finance_entry_pending',
                        'finance_entry_rejected','finance_entry_required','finance_entry_failed','finance_entry_unknown'}:
                    safe = dict(ok=False,state=failure['state'],tab_id=tab,output=str(args.output),
                                login_verified=False,system_write=False)
                    if isinstance(failure.get('entry_tab_id'),str) and re.fullmatch(r'[0-9]+',failure['entry_tab_id']):
                        safe['entry_tab_id']=failure['entry_tab_id']
                    print(json.dumps(safe,ensure_ascii=False))
                    return 2
                raise AccessError('access_failed', 'credentials')
            print(r['stdout'].strip())
            return 0
        username = os.environ.get('FINANCE_CAS_USERNAME', '')
        password = os.environ.get('FINANCE_CAS_PASSWORD', '')
        if conf.get('username') and username and username != conf['username']:
            raise ValueError('密码库账号与已配置账号不一致')
        with browser_lock():
            result = ensure(tab, args.request_id, args.output, username, password)
    print(json.dumps(dict(ok=result['state'] == 'ready', **result), ensure_ascii=False))
    return 0 if result['state'] == 'ready' else 2


def persist_failure(args, result):
    """Preserve an existing intent verbatim apart from the latest safe diagnostic."""
    if not args.output:
        return 'not_requested'
    try:
        prior = json.loads(args.output.read_text()) if args.output.exists() else None
        if prior is not None:
            if (args.action != 'ensure' or not isinstance(prior, dict)
                    or prior.get('request_id') != args.request_id
                    or str(prior.get('tab_id')) != str(args.tab_id)):
                return 'existing_receipt_preserved'
            record = prior
        else:
            record = {'request_id': args.request_id, 'tab_id': args.tab_id,
                      'started_at_utc': stamp()}
            if args.action == 'ensure':
                record['login_submitted'] = False
        record.update(observed_at_utc=stamp(), result=result)
        write(args.output, record)
        return 'saved'
    except (OSError, ValueError, TypeError):
        return 'unavailable'


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('action', choices=['check', 'ensure', 'diagnose', 'inspect-legacy', 'open-legacy',
                                       'check-legacy', 'inspect-legacy-overseas', 'legacy-order-lookup',
                                       'legacy-funding-lookup', 'fresh-session'])
    ap.add_argument('--tab-id')
    ap.add_argument('--expected-userid')
    ap.add_argument('--inspection', type=Path)
    ap.add_argument('--query')
    ap.add_argument('--request-id')
    ap.add_argument('--output', type=Path)
    ap.add_argument('--with-credentials', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--session-only', action='store_true', help='仅接续当前官方登录会话；不访问账号配置、密码库或凭据环境变量，不提交密码登录')
    ap.add_argument('--case-id', help='本次已授权接续的真实案件；安全凭据登录必需')
    ap.add_argument('--allow-credential-login',action='store_true',help='仅会话缺失且本案明确授权时调用已配置密码库；不注销或重认证已有会话')
    ap.add_argument('--fixed-portal', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--credential-reference-only', action='store_true', help=argparse.SUPPRESS)
    ap.add_argument('--keep-internal-tab', action='store_true', help='后台登录期间保持本财务标签，结束恢复原标签；不激活应用')
    ap.add_argument('--foreground', action='store_true', help='仅供兼容；须本次用户新授权才激活窗口，默认静默且不自动前台回退')
    args = ap.parse_args(argv)
    try:
        if args.session_only and args.action != 'ensure':
            raise AccessError('invalid_request', 'validate_request')
        if args.fixed_portal and (not args.session_only or not args.tab_id):
            raise AccessError('invalid_request','validate_request')
        if args.credential_reference_only and not args.allow_credential_login:
            raise AccessError('invalid_request','validate_request')
        if args.allow_credential_login and (args.action!='ensure' or args.session_only or (not args.tab_id and not mac_native_enabled()) or
                not isinstance(args.case_id,str) or not re.fullmatch(r'[a-z][a-z0-9_-]{1,63}',args.case_id)):
            raise AccessError('invalid_request','validate_request')
        if args.tab_id is not None and not re.fullmatch(r'\d+', args.tab_id):
            raise AccessError('invalid_request', 'validate_request')
        if args.action != 'check' and (not args.request_id or not args.output
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', args.request_id)):
            raise AccessError('invalid_request', 'validate_request')
        if args.action == 'inspect-legacy':
            if not args.tab_id or not args.expected_userid:
                raise AccessError('invalid_request', 'validate_request')
            result = inspect_legacy_portal(args.tab_id, args.expected_userid, args.request_id, args.output)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result['ok'] else 2
        if args.action in ('check-legacy', 'inspect-legacy-overseas', 'legacy-order-lookup', 'legacy-funding-lookup'):
            if not args.tab_id or not args.expected_userid or args.output.exists():
                raise AccessError('invalid_request', 'validate_request')
            with browser_lock():
                if args.action.endswith('-lookup'):
                    result = legacy_grid_lookup(args.tab_id, args.expected_userid, args.query, args.action)
                else:
                    inspect = inspect_legacy_module if args.action == 'check-legacy' else inspect_legacy_overseas
                    result = inspect(args.tab_id, args.expected_userid)
            result.update(request_id=args.request_id, tab_id=args.tab_id, expected_userid=args.expected_userid,
                          browser_transport=transport_identity(), observed_at_utc=stamp())
            write(args.output, result)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result['ok'] else 2
        if args.action == 'open-legacy':
            if not args.tab_id or not args.inspection:
                raise AccessError('invalid_request', 'validate_request')
            result = open_legacy_portal(args.tab_id, args.request_id, args.output, json.loads(args.inspection.read_text()))
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result['ok'] else 2
        if args.action == 'fresh-session':
            if (not args.tab_id or args.session_only or args.with_credentials or args.keep_internal_tab or
                    not isinstance(args.case_id, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{1,63}', args.case_id)):
                raise AccessError('invalid_request', 'validate_request')
            return fresh_session(args)
        if args.action=='diagnose':
            if not args.tab_id:raise AccessError('invalid_request','validate_request')
            if args.output.exists():raise ValueError('诊断回执已存在，不覆盖')
            with browser_lock():result=tab_error_surface(args.tab_id)
            result.update(ok=True,state='browser_error_page' if result.get('error_code') else 'origin_observed',login_verified=False,observed_at_utc=stamp())
            write(args.output,result)
            print(json.dumps(result,ensure_ascii=False));return 0
        if args.keep_internal_tab:
            if args.action != 'ensure' or not args.tab_id or args.with_credentials: raise AccessError('invalid_request','validate_request')
            from finance_session import quiet_tab_context
            with quiet_tab_context(args.tab_id,args.output.with_suffix('.tab-context.json'),access_pages=True):
                return run(args)
        return run(args)
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        failure = exc if isinstance(exc, AccessError) else AccessError(
            'invalid_request' if isinstance(exc, ValueError) else 'access_failed', 'access')
        result = failure.record()
        # Invalid caller values are not copied into a durable receipt.
        if failure.stage != 'validate_request':
            result['error_receipt_status'] = persist_failure(args, dict(result))
        print(json.dumps(result, ensure_ascii=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
