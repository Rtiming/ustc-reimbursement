"""财务系统页面会话：找到真实已登录的页、跟进本人登录、在页面上调用固定脚本。

Mac和Windows的固定标签桥只在Bridge里分叉。这里不接触账号密码，也不含具体业务。
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import time
import uuid

HERE = Path(__file__).resolve().parent
MAIN_PATH = 'https://cwzh.ustc.edu.cn/YBX/main.jsp'
LOGIN_SHELL = 'https://cwzh.ustc.edu.cn/YBX/login.html'
CAS_LOGIN = 'https://id.ustc.edu.cn/cas/login'
PORTAL = 'https://cwzh.ustc.edu.cn/WFManager/home2.jsp'


class BatchError(RuntimeError):
    """需要停止整批并告知操作者的情况。"""

    def __init__(self, message, stage='运行', next_step='看日志后重跑；重复出现就把最近结果.json发给维护人'):
        super().__init__(message)
        self.stage, self.next_step = stage, next_step


class NeedLogin(BatchError):
    def __init__(self, message):
        super().__init__(message, stage='登录财务系统', next_step='在Edge完成登录后重跑；工具不代输密码')


def find_tools():
    # 仓库内在同一目录；部署到办公电脑时本工具在“工具\批量导出”，桥在相邻工具包里。
    for candidate in (HERE, HERE.parent / 'ustc-reimbursement' / 'tools'):
        if (candidate / 'windows_edge_bridge.py').is_file():
            return candidate
    raise BatchError('找不到报销工具包的浏览器桥')


class PageError(RuntimeError):
    def __init__(self, message, stage=None, trace=''):
        super().__init__(message)
        self.stage, self.trace = stage, trace

    @property
    def identity_changed(self):
        return 'IDENTITY_CHANGED' in str(self)


class BridgeLost(PageError):
    """Edge没开、扩展没连上或页面不响应；不是程序错误，操作者能处理。"""


class Bridge:
    """Mac和Windows的固定标签桥只在这里分叉。"""

    def __init__(self):
        sys.path.insert(0, str(find_tools()))
        self.windows = sys.platform == 'win32'
        if self.windows:
            import windows_edge_bridge as bridge
        else:
            os.environ['REIMBURSEMENT_EDGE_BACKEND'] = 'edge_native_messaging'
            import mac_edge_bridge as bridge
        self.bridge = bridge
        self.namespace = None
        self.window = None

    @staticmethod
    def _patient(action):
        # 桥一次只跑一个操作，前一个卡住时最长占25秒；等它到期，不把新请求塞进队列。
        deadline = time.monotonic() + 40
        while True:
            try:
                return action()
            except Exception as error:
                if '仍在等待原请求' in str(error) and time.monotonic() <= deadline:
                    time.sleep(1)
                    continue
                raise BridgeLost('BRIDGE_UNAVAILABLE:' + str(error)) from error

    def inventory(self):
        value = self._patient(self.bridge.inventory)
        self.namespace = value.get('tab_id_namespace')
        return value

    def bind(self, tab):
        self.window = str(tab['window_id'])
        if not self.windows:
            # finance_access读这两个环境变量定位Mac后台通道的目标窗口。
            os.environ['REIMBURSEMENT_EDGE_TAB_NAMESPACE'] = self.namespace
            os.environ['REIMBURSEMENT_EDGE_WINDOW_ID'] = self.window

    def new_window(self):
        if self.windows:
            value = self.bridge.request('create-finance-window', {}, timeout=15)
        else:
            value = self.bridge.new_finance_window()
        if value.get('window_created') is not True or value.get('window_focus_requested') is not False:
            raise BatchError('后台工作窗未取得明确回执，未重复开窗')
        return value

    def evaluate(self, source, tab, timeout=15, access=False):
        if self.windows:
            return self._patient(lambda: self.bridge.evaluate(source, tab, timeout=timeout, access=access))
        return self._patient(lambda: self.bridge.evaluate(source, tab, timeout=timeout, access=access,
                                                          tab_id_namespace=self.namespace, expected_window_id=self.window))

    def close(self, tab):
        try:
            if self.windows:
                self.bridge.request('tab-close', {'tab_id': str(tab)}, timeout=10)
            else:
                self.bridge.close_tab(str(tab), tab_id_namespace=self.namespace, expected_window_id=self.window)
        except Exception:
            # 关不掉工作窗不影响成品，留给用户手动关。
            pass


class Page:
    """单个已登录财务标签上的页面侧调用：先启动，再轮询，避开单次桥接20秒上限。"""
    INSTALL_KEY = '__billBatchSource'
    CALL_KEY = '__billBatchCall'

    def __init__(self, bridge, tab):
        self.bridge, self.tab = bridge, tab
        self.source_sha = None

    def install(self, source):
        self.source_sha = hashlib.sha256(source.encode()).hexdigest()
        wrapped = ('(()=>{if(window.%s===%s)return "kept";(0,eval)(%s);window.%s=%s;return "installed"})()'
                   % (self.INSTALL_KEY, json.dumps(self.source_sha), json.dumps(source), self.INSTALL_KEY, json.dumps(self.source_sha)))
        self.bridge.evaluate(wrapped, self.tab, timeout=15)

    def call(self, function, config, timeout):
        token = uuid.uuid4().hex
        start = ("(()=>{const k=%s,t=%s;window[k]={t,done:false};Promise.resolve().then(()=>%s(%s))"
                 ".then(v=>{window[k]={t,done:true,value:v}},e=>{window[k]={t,done:true,error:String(e&&e.message||e)}});return 'started'})()"
                 % (json.dumps(self.CALL_KEY), json.dumps(token), function, json.dumps(config, ensure_ascii=False)))
        self.bridge.evaluate(start, self.tab, timeout=15)
        poll = ("(()=>{const s=window[%s];if(!s||s.t!==%s)return '{\"lost\":true}';return s.done?JSON.stringify(s):'{\"done\":false}'})()"
                % (json.dumps(self.CALL_KEY), json.dumps(token)))
        deadline, delay = time.monotonic() + timeout, 0.03
        while time.monotonic() < deadline:
            state = json.loads(self.bridge.evaluate(poll, self.tab, timeout=15))
            if state.get('lost'):
                raise BatchError('页面调用状态丢失（工作页可能被刷新）')
            if state.get('done'):
                if 'error' in state:
                    raise PageError(state['error'])
                return state['value']
            time.sleep(delay)
            delay = min(delay * 1.5, 0.25)
        raise PageError('PAGE_CALL_TIMEOUT')

    def reset_print_state(self):
        self.bridge.evaluate("delete window.__ustcFormalPrintApiV1;'cleared'", self.tab, timeout=10)


PROBE = r'''(async()=>{const $=window.jQuery;
 if(!$||!$.UC||!$.getProjID||$.getProjID()!=='WF_YBX')return {ready:false,why:'not_ybx'};
 const uid=$.UC.bindData('#0-userinfo.userid#');if(!uid)return {ready:false,why:'no_user'};
 const r=await new Promise(ok=>$.ajax({type:'POST',url:'loadDefinition.action?type=W',data:{winno:'70',projid:'WF_YBX'},dataType:'json',async:true,timeout:8000})
  .done(v=>ok({ok:Array.isArray(v&&v.funcs)})).fail(x=>ok({ok:false,status:x.status})));
 return {ready:r.ok,uid,uname:$.UC.bindData('#0-userinfo.username#'),http:r.status??null};})()'''


def probe(bridge, tab):
    """旧页显示main.jsp不代表会话有效，必须真发一次后端读取。"""
    source = ("(()=>{window.__billBatchProbe=null;" + PROBE +
              ".then(v=>window.__billBatchProbe=JSON.stringify(v),e=>window.__billBatchProbe=JSON.stringify({ready:false,why:String(e)}));return 'started'})()")
    bridge.evaluate(source, tab, timeout=6)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        value = bridge.evaluate("String(window.__billBatchProbe||'')", tab, timeout=5)
        if value and value != 'null':
            return json.loads(value)
        time.sleep(0.2)
    return {'ready': False, 'why': 'probe_timeout'}


TO_PORTAL = r'''JSON.stringify((()=>{const p=location.pathname.replace(/;jsessionid=[^/]+/ig,'');
 if(location.origin!=='https://cwzh.ustc.edu.cn'||p!=='/YBX/login.html')throw new Error('wrong_finance_login_entry');
 location.assign('https://cwzh.ustc.edu.cn/WFManager/home2.jsp');return {state:'portal_opened'};})())'''


# 门户“智能报销”链接里已带学校签发的入口地址；用它进入子系统，不点按钮、不开新标签。
from finance_access import FINANCE_ENTRY as ENTER_SYSTEM


def _usable(tab, windows):
    if tab.get('path') != MAIN_PATH or tab.get('discarded') or tab.get('loading'):
        return False
    # 最小化窗口里的页面常被冻结，探测会卡到桥的操作上限，直接跳过。
    window = windows.get(tab.get('window_id')) or {}
    return not window.get('minimized')


def _own_tab(state_dir):
    path = state_dir / '工作窗.json'
    try:
        return str(json.loads(path.read_text(encoding='utf-8'))['tab_id'])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def session_alive(bridge, tab):
    """判断别的标签是不是真的已登录：同源读一次门户，过期会被302到认证页。不碰认证页本身。"""
    bridge.bind(tab)
    if tab['path'] == MAIN_PATH:
        return probe(bridge, tab['tab_id']).get('ready') is True
    bridge.evaluate("window.__billBatchAlive=null;fetch('/WFManager/home2.jsp',{redirect:'manual',credentials:'include'})"
                    ".then(r=>window.__billBatchAlive=r.type+':'+r.status,()=>window.__billBatchAlive='error');'started'",
                    tab['tab_id'], timeout=8, access=True)
    for _ in range(25):
        time.sleep(0.2)
        value = bridge.evaluate("String(window.__billBatchAlive||'')", tab['tab_id'], timeout=8, access=True)
        if value and value != 'null':
            return value == 'basic:200'
    return False


def logged_in_elsewhere(bridge, mine, tabs, windows):
    for tab in tabs:
        if tab['tab_id'] == mine['tab_id'] or tab.get('path') not in (PORTAL, MAIN_PATH) or tab.get('discarded') or tab.get('loading'):
            continue
        if (windows.get(tab.get('window_id')) or {}).get('minimized'):
            continue
        try:
            if session_alive(bridge, tab):
                return True
        except Exception:
            continue
    return False


def advance_login(bridge, mine, acted):
    """只在本工具开的标签上走官方跳转；账号密码始终由本人输入。返回是否执行了跳转。"""
    path, tab = mine['path'], mine['tab_id']
    now = time.monotonic()
    # 页面刚跳转时还没稳定，同一路径12秒内不重复动作。
    if now - acted.get(path, -99) < 12:
        return False
    if path == LOGIN_SHELL:
        source = TO_PORTAL
    elif path == PORTAL:
        source = ENTER_SYSTEM
    else:
        return False
    acted[path] = now
    bridge.evaluate(source, tab, timeout=8, access=True)
    return True


def ensure_page(bridge, state_dir, wait_login, say):
    """返回(Page, 账号信息, 用完要关的工作标签)；未登录时等待本人登录，不接触密码。"""
    inventory = bridge.inventory()
    windows = {w.get('window_id'): w for w in inventory.get('windows') or []}
    own = _own_tab(state_dir)
    for tab in inventory['tabs']:
        if not _usable(tab, windows):
            continue
        try:
            bridge.bind(tab)
            info = probe(bridge, tab['tab_id'])
        except Exception:
            continue
        if info.get('ready'):
            return Page(bridge, tab['tab_id']), info, (tab['tab_id'] if tab['tab_id'] == own else None)
    previous = [t for t in inventory['tabs'] if t['tab_id'] == own and not t.get('discarded')]
    if previous:
        # 上次未登录时留下的工作窗，接着用，不反复开新窗口。
        tab_id = own
    else:
        say('没有可用的财务页，在后台开一个工作窗（不抢焦点）。')
        created = bridge.new_window()
        tab_id = str(created['tab_id'])
        (state_dir / '工作窗.json').write_text(json.dumps({'tab_id': tab_id}), encoding='utf-8')
    deadline, told, acted, replaced, checked = time.monotonic() + wait_login, False, {}, 0, 0.0
    while True:
        inventory = bridge.inventory()
        windows = {w.get('window_id'): w for w in inventory.get('windows') or []}
        mine = next((t for t in inventory['tabs'] if t['tab_id'] == tab_id), None)
        if mine is None:
            (state_dir / '工作窗.json').unlink(missing_ok=True)
            raise NeedLogin('工作窗被关闭了，请重新运行。')
        bridge.bind(mine)
        if not mine.get('loading'):
            try:
                if mine['path'] == MAIN_PATH:
                    info = probe(bridge, tab_id)
                    if info.get('ready'):
                        return Page(bridge, tab_id), info, tab_id
                else:
                    advance_login(bridge, mine, acted)
            except Exception:
                # 跳转瞬间页面不可读是常态，下一轮按新地址继续。
                pass
        # 本人在别的窗口登录时这页不会自己刷新，放久了还会被Edge冻结；有真实登录就换新窗，靠单点登录直接进。
        if mine['path'] == CAS_LOGIN and replaced < 2 and time.monotonic() - checked > 5:
            checked = time.monotonic()
            if logged_in_elsewhere(bridge, mine, inventory['tabs'], windows):
                say('检测到已在别的窗口登录，换一个新工作窗继续（旧的登录窗可手动关闭）。')
                created = bridge.new_window()
                tab_id = str(created['tab_id'])
                (state_dir / '工作窗.json').write_text(json.dumps({'tab_id': tab_id}), encoding='utf-8')
                acted.clear()
                replaced += 1
                time.sleep(1.5)
                continue
        if mine['path'] == CAS_LOGIN and not told:
            say('财务系统未登录：请切到Edge的统一身份认证页面完成登录，登录后这里会自动继续（最多等%d秒）。' % wait_login)
            told = True
        if time.monotonic() > deadline:
            raise NeedLogin('财务系统未登录：请在Edge里完成登录后重跑（工具不代输密码）。当前页面：' + str(mine['path']))
        time.sleep(1.5)


def release(bridge, opened, state_dir):
    if opened:
        bridge.close(opened)
        (state_dir / '工作窗.json').unlink(missing_ok=True)
