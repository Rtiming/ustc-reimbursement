"""通过本机财务桥整理会话；整个过程不派发财务业务写入。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
import socket
from pathlib import Path
import subprocess
import sys
import time

from assistant_files import atomic_json, read_json
from finance_account import AccountContext, USER_ID, configured_account, select_reusable

PORTAL = 'https://cwzh.ustc.edu.cn/WFManager/home2.jsp'
RECOVERY_LEVELS = {1: 'reuse', 2: 'portal_reentry', 3: 'existing_cas', 4: 'credential_login', 5: 'owner_login'}

ROOT = Path(__file__).resolve().parents[1]
MAINTENANCE_CASE = 'session-hygiene'


def target_account(service, case_id=None, userid=None):
    registered = service.account_context(case_id) if case_id else None
    default = configured_account(service.root)
    if registered:
        registered.bind(userid)
        if registered.modern:
            return registered
        userid = registered.userid
    if case_id and not userid:
        raise ValueError('本案未登记登录账号，须明确指定学校账号')
    if default and userid in (None, default.userid):
        return default
    if USER_ID.fullmatch(userid or ''):
        return AccountContext(userid, userid, modern=False)
    raise ValueError('请指定本机登记的案件或学校账号')


@contextmanager
def binding(service, snapshot, tab):
    values = {'REIMBURSEMENT_ACCOUNT_WORKSPACE': str(service.root)}
    if sys.platform == 'darwin':
        values.update(REIMBURSEMENT_EDGE_TAB_NAMESPACE=snapshot['tab_id_namespace'],
                      REIMBURSEMENT_EDGE_WINDOW_ID=tab['window_id'])
    previous = {key: os.environ.get(key) for key in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# 只读原页标题与正文开头识别网关错误页（502/503/504）；不读取表单值或凭据。
PAGE_ERROR_PROBE = r"""JSON.stringify((()=>{
 const head=((document.title||'')+' '+((document.body&&document.body.innerText)||'').slice(0,160)).replace(/\s+/g,' ').trim();
 const m=/\b(50[234])\s+(Gateway Time-?out|Bad Gateway|Service (Temporarily )?Unavailable)/i.exec(head);
 return {state:'page_error_probe',http_status:m?Number(m[1]):null,login_form:!!document.querySelector('input[type=password]')};
})())"""
GATEWAY_STATUSES = {502, 503, 504}
GATEWAY_RETRY_LIMIT = 3
GATEWAY_WINDOW_SECONDS = 3600


class NativeSessions:
    def __init__(self, service, case_id):
        from finance_backend import backend
        if backend() != 'edge_native_messaging':
            raise ValueError('会话整理须使用正式Native Messaging财务桥')
        if sys.platform == 'darwin':
            import mac_edge_bridge as bridge
        else:
            import windows_edge_bridge as bridge
        self.service, self.case_id, self.bridge = service, case_id, bridge

    def inventory(self):
        snapshot = self.bridge.inventory()
        if sys.platform == 'win32':
            snapshot['epoch'] = self.bridge.status()['epoch']
        if (snapshot.get('tab_inventory_complete') is not True
                or not isinstance(snapshot.get('session_tabs'), list)):
            raise ValueError('财务扩展缺会话整理能力或完整盘点，先更新已登记的财务桥')
        return snapshot

    def foreground(self, snapshot):
        if sys.platform == 'win32':
            return {'source': 'native_messaging_host', 'hwnd': int(snapshot['frontmost_bundle_id'].removeprefix('windows-hwnd-')),
                    'pid': snapshot['frontmost_process_id']}
        from finance_invoice_retry import foreground_sample
        return foreground_sample()

    def subinventory(self, snapshot, tab_id):
        return {**snapshot, 'session_tabs': [row for row in snapshot['session_tabs'] if row['tab_id'] == tab_id]}

    def portal(self, snapshot, row, account, name, *, navigate):
        """门户页只读不导航：只读检查走页内契约；进入子系统由扩展另开后台标签，门户标签原样保留。"""
        from edge_runtime import browser_lock
        from finance_page_contracts import portal_contract, portal_source
        config = portal_contract(name)
        tab_id = row['tab_id']
        options = {'expected_window_id': row['window_id']}
        if sys.platform == 'darwin':
            options['tab_id_namespace'] = snapshot['tab_id_namespace']
        else:
            options['expected_epoch'] = snapshot['epoch']
        if not navigate:
            source = portal_source(name, navigate=False, expected_userid=account.userid)
            with browser_lock():
                value = self.bridge.evaluate(source, tab_id, access=True, timeout=6, **options)
            return json.loads(value)
        from finance_portal_entry import open_entry
        with browser_lock():
            result = open_entry(self.bridge, tab_id, name, expected_userid=account.userid, binding=options)
        if result['state'] != 'finance_entry_opened':
            return {**result, 'tab_id': tab_id, 'portal_tab_id': tab_id}
        new_tab = result['new_tab_id']
        result = {**result, 'portal_tab_id': tab_id}
        portal_path = config['origin'] + config['path']
        landing = config['origin'] + config['entry']['landing_path']
        deadline = time.monotonic() + 12
        current = None
        while time.monotonic() < deadline:
            fresh = self.inventory()
            if fresh['epoch'] != snapshot['epoch']:
                raise ValueError('门户另开标签后桥连接身份变化，保留原页')
            portal_now = next((r for r in fresh['session_tabs'] if r['tab_id'] == tab_id), None)
            result['portal_preserved'] = bool(portal_now and portal_now['window_id'] == row['window_id']
                                              and portal_now['path'] == portal_path)
            subset = self.subinventory(fresh, new_tab)
            current = next(iter(subset['session_tabs']), None)
            if current and current['window_id'] != row['window_id']:
                raise ValueError('另开的入口标签窗口变化，保留原页')
            if current and current['loading'] is False:
                path = current['path']
                if path == landing:
                    observed = self.inspect(subset, account)[0]
                    if observed.get('identity_verified') or observed.get('http_status') in (401, 403, 404):
                        valid = observed['userid'] == account.userid and (
                            observed.get('reusable') if name == '智能报销' else observed['identity_verified'])
                        return {**result, 'state': 'ready' if valid else 'target_account_or_backend_unverified',
                                'landing_path': path, 'tab_id': new_tab, 'verified_userid':
                                account.userid if valid else None}
                elif path in {'https://id.ustc.edu.cn/cas/login', config['origin']+'/YBX/login.html'}:
                    return {**result, 'state': 'portal_session_expired', 'landing_path': path, 'tab_id': new_tab}
            time.sleep(.25)
        return {**result, 'state': 'portal_landing_unconfirmed', 'tab_id': new_tab,
                'landing_path': current['path'] if current else None}

    def page_error(self, snapshot, row):
        from edge_runtime import browser_lock
        options = {'expected_window_id': row['window_id']}
        if sys.platform == 'darwin':
            options['tab_id_namespace'] = snapshot['tab_id_namespace']
        else:
            options['expected_epoch'] = snapshot['epoch']
        try:
            with browser_lock():
                value = self.bridge.evaluate(PAGE_ERROR_PROBE, row['tab_id'], access=True, timeout=6, **options)
            return json.loads(value)
        except (RuntimeError, OSError, ValueError, TimeoutError):
            return {}

    def inspect(self, snapshot, account):
        from finance_account import inspect_sessions
        return inspect_sessions(self.service.root, account, snapshot=snapshot, verify_backend=True)['tabs']

    def close(self, snapshot, tab):
        args = {key: tab[key] for key in ('tab_id', 'path', 'active', 'frozen', 'discarded')}
        args.update(expected_window_id=tab['window_id'], expected_epoch=snapshot['epoch'])
        if sys.platform == 'darwin':
            result = self.bridge.tidy_close_tab(args, snapshot['tab_id_namespace'])
        else:
            result = self.bridge.request('tidy-close-tab', args, timeout=8)
        if (result.get('closed') is not True or result.get('tab_id') != tab['tab_id']
                or result.get('window_id') != tab['window_id']):
            raise RuntimeError('原生关页未确认')

    def open(self, snapshot, request_id, output):
        from edge_runtime import browser_lock
        from finance_page_open import open_page
        window = snapshot['windows'][0]
        with binding(self.service, snapshot, window), browser_lock():
            return open_page(self.case_id, request_id, None, output, silent=True)

    def login(self, snapshot, tab, request_id, output, credential):
        # 沿现有原生入口提交一次认证。缺凭据时只导航到本人的登录关口。
        cmd = [self.service.python, str(ROOT/'tools/finance_access.py'), 'ensure',
               '--case-id', self.case_id, '--request-id', request_id,
               '--tab-id', tab['tab_id'], '--output', str(output)]
        cmd.extend(['--allow-credential-login', '--credential-reference-only'] if credential else ['--session-only', '--fixed-portal'])
        with binding(self.service, snapshot, tab):
            env = os.environ.copy()
            env.pop('REIMBURSEMENT_REGISTERED_ACCOUNT', None)
            result = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True,
                                    text=True, encoding='utf-8', timeout=130)
        value = json.loads(result.stdout)
        return {key: value[key] for key in ('state', 'tab_id', 'error_code',
                'credential_login_state', 'login_submitted', 'credential_source') if key in value}


def pending_protections(service, case_id):
    """从当前pending及其冻结输入取原标签；缺原绑定时保留所有候选。"""
    protected = set()
    unbound = False
    own_pending = False
    paths = [service.root/'data/operator_default.json',
             *(service.root/'cases').glob('*/operator.json')]
    for operator in paths:
        if not operator.is_file():
            continue
        owner = read_json(operator)['case_id']
        _, bundle = service.resolve(owner)
        pending_path = bundle['state'].parent/'pending_write.json'
        if not pending_path.exists():
            continue
        own_pending |= owner == case_id
        try:
            pending = read_json(pending_path)
            proof = pending.get('verification', {})
            evidence = [pending, proof]
            for field in ('input', 'save_receipt', 'submission_plan', 'plan', 'prepare'):
                ref = proof.get(field)
                if isinstance(ref, str) and Path(ref).is_file():
                    evidence.append(read_json(Path(ref)))
            output = pending.get('output_directory')
            if isinstance(output, str):
                request = Path(output)/'request.json'
                if request.is_file():
                    evidence.append(read_json(request).get('parameters', {}))
            ids = {str(doc.get('tab_id')) for doc in evidence if isinstance(doc, dict)
                   and str(doc.get('tab_id')).isdigit()}
        except (OSError, TypeError, ValueError, AttributeError):
            ids = set()
        protected.update(ids)
        unbound |= not ids
    return protected, unbound, own_pending


def waiting_tabs(ledger, snapshot):
    keep = set()
    for path in ledger.parent.glob('*/entry.json'):
        record = read_json(path)
        if record.get('tab_id'):
            keep.add(record['tab_id'])
            continue
        receipt_path = Path(record['open_receipt'])
        if receipt_path.parent != path.parent or not receipt_path.exists():
            continue
        previous = read_json(receipt_path).get('before', {}).get('all_tab_ids')
        if isinstance(previous, list):
            # 未获原生创建ID时只保护新增候选，不能领用其中任何一页做认证。
            keep.update(tab['tab_id'] for tab in snapshot['session_tabs'] if tab['tab_id'] not in previous)
    return keep


def foreground_preserved(report, before, after):
    return (report['foreground_before'] == report['foreground_after']
            and {row['tab_id'] for row in before['session_tabs'] if row.get('foreground')}
            <= {row['tab_id'] for row in after['session_tabs'] if row.get('foreground')})


def classify(rows, account, *, protected=(), unbound=False, waiting=(), keep_tab=None, keep_serial=None):
    groups = {}
    for row in rows:
        tab = row['tab_id']
        reason = ('原任务写入待核' if tab in protected or unbound else
                  '本人前台正在使用' if row.get('foreground') else
                  '本次案件的有效草稿' if keep_serial and row.get('serial') == keep_serial and row['reusable'] else
                  '本次请求保留原页' if tab == keep_tab and row['reusable'] else
                  '原登录意图待本人或原任务续办' if tab in waiting else
                  '非财务统一认证' if not row.get('finance_scope', True) else None)
        row['reusable'] = row.setdefault('backend_reusable', row['reusable'])
        if row['reusable']:
            groups.setdefault((row['userid'], row.get('serial')), []).append(row)
        if reason:
            row.update(classification='protected', reason=reason)
        elif row.get('loading'):
            row.update(classification='protected', reason='标签仍在导航')
        elif row.get('discarded') or row.get('frozen'):
            row.update(classification='invalid', reason='discarded' if row.get('discarded') else 'frozen')
        elif row.get('http_status') in (401, 403, 404):
            row.update(classification='invalid', reason='HTTP '+str(row['http_status']))
        elif row['reusable']:
            row.update(classification='valid', reason='账号及后端已核实')
        elif row['page_type'] in {'cas', 'finance-login'}:
            row.update(classification='invalid', reason='失效登录页')
        else:
            row.update(classification='protected', reason='后端有效性未确认')
    for (userid, _), group in groups.items():
        keep = (next((row for row in group if row['classification'] == 'protected'), None)
                or (select_reusable(group, account) if userid == account.userid else group[0]))
        for row in group:
            if row is not keep and row['classification'] == 'valid':
                row.update(reusable=False, classification='invalid', reason='同账号同上下文重复页')
    selected = select_reusable(rows, account)
    # D0021：同账号已核实的门户留一个作会话恢复锚点（D0009第2级要从它另开标签重进），多出来的才关。
    anchors = [row for row in rows if row['page_type'] == 'finance-portal' and row.get('identity_verified')
               and row['userid'] == account.userid and row.get('reason') == '后端有效性未确认']
    for index, row in enumerate(anchors):
        if index == 0:
            row.update(classification='protected', reason='同账号门户，留作会话恢复锚点')
        elif selected:
            row.update(classification='invalid', reason='同账号重复门户页')
    # 优先保留当前草稿上下文，其后才是空白入口和设备登记偏好。
    candidates = [row for row in rows if row['reusable'] and row.get('serial')]
    return select_reusable(candidates, account) or select_reusable(rows, account)


def retire_gateway_failure(port, snapshot, rows, intent, ledger, pending, report):
    """原入口页已停在网关错误（502/503/504），或已离开财务service的统一认证结果页时，
    结束原意图，关闭该页并换新页重登。

    网关错误是学校服务失败而非账号或密码错误，原意图不会再自行完成。每小时至多结束3个，
    超过即保留原意图并报告稍后重试，避免反复提交凭据。返回剩余意图（已结束则为空）。
    """
    row = next((r for r in rows if r['tab_id'] == intent.get('tab_id')), None)
    probe = getattr(port, 'page_error', None)
    if row is None or row.get('loading') or probe is None:
        return intent
    observed = probe(snapshot, row)
    if observed.get('http_status') in GATEWAY_STATUSES and not observed.get('login_form'):
        signal, status = 'gateway_error_page', observed['http_status']
    elif (row.get('page_type') == 'cas' and row.get('finance_scope') is False
          and row.get('path') == 'https://id.ustc.edu.cn/cas/login'):
        # 财务登录页恒带指向财务系统的service；提交后停在无service的统一认证页，
        # 说明原登录已离开财务入口（网关错误等提交结果页），扩展也不允许读取该页。
        signal, status = 'cas_left_finance_service', None
    else:
        return intent
    history_path = ledger/'gateway-retries.json'
    history = read_json(history_path) if history_path.exists() else []
    now = time.time()
    recent = [item for item in history if now - item.get('at', 0) < GATEWAY_WINDOW_SECONDS]
    report['gateway_error'] = {'tab_id': row['tab_id'], 'signal': signal, 'http_status': status,
                               'path': row.get('path'), 'retries_last_hour': len(recent)}
    if len(recent) >= GATEWAY_RETRY_LIMIT:
        report['gateway_error']['retired'] = False
        report['next'] = '学校统一认证或财务网关一小时内连续出错，已重试3次；稍后再次调用会自动重登'
        return intent
    atomic_json(ledger/(intent['request_id']+'-gateway-retired.json'),
                {**intent, 'retired_at_utc': datetime.now(timezone.utc).isoformat(),
                 'signal': signal, 'http_status': status, 'tab_path': row.get('path')})
    atomic_json(history_path, recent+[{'at': now, 'request_id': intent['request_id'],
                                       'signal': signal, 'http_status': status}])
    pending.unlink(missing_ok=True)
    report['gateway_error']['retired'] = True
    try:
        port.close(snapshot, row)
        report['closed_tab_ids'].append(row['tab_id'])
    except (RuntimeError, OSError, ValueError):
        report['gateway_error']['close_failed'] = True
    return {}


def tidy(service, account, output, *, case_id=None, probe_only=False, if_needed=False,
         preserve_original=False, keep_tab=None, port=None):
    """盘点及独立回读均使用原生标签ID；开页意图随设备和账号续办。"""
    port = port or NativeSessions(service, case_id or MAINTENANCE_CASE)
    output = Path(output)
    if output.exists():
        raise ValueError('保留原会话回执，不再次派发')
    started = time.monotonic()
    report = {'ok': False, 'state': 'inventoried', 'action': 'access-sessions',
              'device': socket.gethostname().split('.')[0].lower(),
              'userid': account.userid, 'silent': True, 'system_write': False,
              'closed_tab_ids': [], 'new_tab_id': None, 'timing_seconds': {},
              'started_at_utc': datetime.now(timezone.utc).isoformat()}
    key = hashlib.sha256(account.userid.encode()).hexdigest()[:24]
    ledger = service.root/'.local/finance-session-tidy'/key
    ledger.mkdir(mode=0o700, parents=True, exist_ok=True)
    pending = ledger/'entry.json'
    portal_pending = ledger/'portal-attempt.json'
    intent = read_json(pending) if pending.exists() else {}
    stage = 'inventory'
    before = None

    def record_stage(name, start):
        report['timing_seconds'][name] = round(time.monotonic()-start, 3)

    try:
        before = port.inventory()
        report['foreground_before'] = port.foreground(before)
        waiting = waiting_tabs(ledger, before)
        protected, unbound, own_pending = pending_protections(service, case_id)
        keep_serial = None
        if case_id and not if_needed:
            _, paths = service.resolve(case_id)
            keep_serial = read_json(paths['form']).get('serial')
        options = dict(protected=protected, unbound=unbound, waiting=waiting,
                       keep_tab=keep_tab, keep_serial=keep_serial)
        rows = port.inspect(before, account)
        report['before'] = rows
        selected = classify(rows, account, **options)
        record_stage('inventory', started)
        report['reused_tab_id'] = selected['tab_id'] if selected else None
        report['protected_tabs'] = [row for row in rows if row['classification'] == 'protected']
        stopped = probe_only or preserve_original or own_pending or unbound
        working = before

        @contextmanager
        def level(number):
            nonlocal stage
            stage = RECOVERY_LEVELS[number]
            begin = time.monotonic()
            report['recovery_level'] = number
            try:
                yield
            finally:
                record_stage(stage, begin)

        report['recovery_level'] = 1
        report['timing_seconds']['reuse'] = report['timing_seconds']['inventory']
        if not stopped and not selected:
            # 已登记的未知导航只读回查，不再次派发同一级。
            with level(2):
                sources = [row for row in rows if row['page_type'] == 'finance-portal'
                           and row['path'] == PORTAL and row.get('userid') in (None, account.userid)
                           and not (row.get('foreground') or row.get('loading') or row.get('frozen')
                                    or row.get('discarded') or row['tab_id'] in protected | waiting)]
                sources.sort(key=lambda row: not row.get('identity_verified'))
                portal_intent = read_json(portal_pending) if portal_pending.exists() else {}
                if portal_intent and portal_intent.get('epoch') == before['epoch']:
                    if 'tabs_before' in portal_intent:
                        # 另开标签的意图：门户本身不动，只核对之后新出现的标签。
                        opened = [row for row in rows if row['tab_id'] not in set(portal_intent['tabs_before'])]
                        if any(row.get('loading') or not (row.get('identity_verified') and row.get('userid') == account.userid)
                               for row in opened):
                            raise ValueError('门户另开的标签结果未核实，保留原意图')
                        portal_pending.unlink(missing_ok=True)
                    else:
                        unresolved = next((row for row in rows if row['tab_id'] == portal_intent.get('tab_id')), None)
                        if unresolved and (unresolved['page_type'] == 'finance-portal' or unresolved.get('loading')):
                            raise ValueError('原门户导航结果未核实，保留原意图')
                if sources and not intent:
                    source = sources[0]
                    report['portal_attempt'] = {'tab_id':source['tab_id'], 'state':'navigation_intent'}
                    atomic_json(portal_pending, {'tab_id': source['tab_id'], 'epoch': before['epoch'],
                                                 'receipt': str(output), 'tabs_before': sorted(before['all_tab_ids'])})
                    atomic_json(output, report)
                    result = port.portal(before, source, account, '智能报销', navigate=True)
                    report['portal_attempt'] = {'tab_id':source['tab_id'], **result}
                    if result['state'] == 'portal_landing_unconfirmed':
                        raise ValueError('原门户落地页未核实，保留原意图')
                    portal_pending.unlink(missing_ok=True)
                    working = port.inventory()
                    rows = port.inspect(working, account)
                    selected = classify(rows, account, **options)
            login = {}
            if not selected:
                with level(3):
                    present = set(working['all_tab_ids'])
                    if intent.get('tab_id') in present and not intent.get('manual_login'):
                        intent = retire_gateway_failure(port, working, rows, intent, ledger, pending, report)
                        present = set(working['all_tab_ids'])-set(report['closed_tab_ids'])
                    if intent and (not intent.get('tab_id') or intent['tab_id'] in present):
                        report['state'] = 'original_entry_retained'
                        if intent.get('manual_login') and intent.get('tab_id') in present:
                            login = {'state':'owner_login_required', 'tab_id':intent['tab_id']}
                    else:
                        request_id = 'tidy-'+str(time.time_ns())
                        open_path = ledger/(request_id+'-open.json')
                        intent = {'request_id':request_id, 'open_receipt':str(open_path)}
                        atomic_json(pending, intent)
                        opened = port.open(working, request_id, open_path)
                        tab_id = opened.get('new_tab_id')
                        if not opened.get('page_opened') or not tab_id:
                            raise ValueError('原新开页结果不明确，保留开页意图')
                        report['new_tab_id'] = tab_id
                        intent['tab_id'] = tab_id
                        atomic_json(pending, intent)
                        working = port.inventory()
                        if working['epoch'] != before['epoch']:
                            raise ValueError('开页后桥连接身份变化，保留原页')
                        tab = next(item for item in working['tabs'] if item['tab_id'] == tab_id)
                        login = port.login(working, tab, request_id, ledger/(request_id+'-session.json'), False)
                        report['session_login'] = login
                        intent['tab_id'] = login.get('tab_id') or tab_id
                        atomic_json(pending, intent)
                if login.get('state') == 'owner_login_required' and account.credential_reference and not intent.get('manual_login'):
                    with level(4):
                        auth_id = intent['request_id']+'-auth'
                        tab = next(item for item in working['tabs'] if item['tab_id'] == intent['tab_id'])
                        login = port.login(working, tab, auth_id, ledger/(auth_id+'-login.json'), True)
                        report['credential_login'] = login
                        intent['tab_id'] = login.get('tab_id') or tab['tab_id']
                        atomic_json(pending, intent)
                if login.get('state') in {'owner_login_required', 'challenge_required', 'owner_interaction_required',
                                           'credential_required', 'login_required'}:
                    with level(5):
                        tab_id = intent['tab_id']
                        report.update(state='owner_login_required', login_tab_id=tab_id,
                                      login_prompt_new=not intent.get('manual_login'),
                                      next=f'请本人在{report["device"]}的标签{tab_id}登录')
                        intent['manual_login'] = True
                        atomic_json(pending, intent)
                elif login:
                    report['state'] = login.get('state', 'login_unconfirmed')
                if report['new_tab_id'] or login:
                    working = port.inventory()
                    options['waiting'] = waiting_tabs(ledger, working)
                    rows = port.inspect(working, account)
                    selected = classify(rows, account, **options)
        if stopped and not probe_only:
            report['state'] = 'original_page_protected'

        if working['epoch'] != before['epoch']:
            raise ValueError('整理期间财务桥连接身份变化')
        # 先核实可工作的同账号页，再处理失效标签。关页失败保留原回执和标签。
        if selected and not stopped:
            if intent.get('tab_id') == selected['tab_id'] or intent.get('manual_login'):
                options['waiting'].discard(intent.get('tab_id'))
                pending.unlink(missing_ok=True)
                classify(rows, account, **options)
            stage = 'close'
            begin = time.monotonic()
            for row in rows:
                if row['classification'] != 'invalid' or row['tab_id'] in options['waiting']:
                    continue
                if row['tab_id'] == selected['tab_id']:
                    continue
                report['close_intent_tab_id'] = row['tab_id']
                atomic_json(output, report)
                port.close(working, row)
                report['closed_tab_ids'].append(row['tab_id'])
                report.pop('close_intent_tab_id')
            record_stage(stage, begin)
        else:
            stopped = True

        stage = 'readback'
        begin = time.monotonic()
        after = port.inventory() if not stopped else working
        if before['epoch'] != after['epoch']:
            raise ValueError('整理期间财务桥连接身份变化')
        if set(report['closed_tab_ids']) & set(after['all_tab_ids']):
            raise ValueError('独立盘点仍发现待关闭标签')
        final = port.inspect(after, account) if not stopped else rows
        selected = classify(final, account, **options) if not stopped else selected
        report['after'] = final
        report['protected_tabs'] = [row for row in final if row['classification'] == 'protected']
        report['foreground_after'] = port.foreground(after)
        report['foreground_preserved'] = foreground_preserved(report, before, after)
        report['selected_tab_id'] = selected['tab_id'] if selected else None
        report['window_id'] = selected['window_id'] if selected else None
        report['tab_id_namespace'] = after.get('tab_id_namespace')
        report['ok'] = bool((selected or probe_only) and report['foreground_preserved'])
        if selected and intent.get('tab_id') == selected['tab_id']:
            pending.unlink(missing_ok=True)
        if selected:
            portal_pending.unlink(missing_ok=True)
        if selected and report['state'] != 'original_page_protected':
            report['state'] = 'ready'
        elif report['state'] == 'ready':
            report['state'] = 'target_account_or_backend_unverified'
        if not report['foreground_preserved']:
            report['state'] = 'foreground_changed'
        record_stage(stage, begin)
    except (OSError, RuntimeError, ValueError, KeyError, StopIteration, subprocess.SubprocessError) as exc:
        report.update(ok=False, state='tidy_unconfirmed', failed_stage=stage, error_type=type(exc).__name__)
        try:
            after = port.inventory()
            if before and after['epoch'] == before['epoch']:
                unresolved = report.get('close_intent_tab_id')
                if unresolved and unresolved not in after['all_tab_ids']:
                    report['closed_tab_ids'].append(unresolved)
                    report.pop('close_intent_tab_id')
                report['foreground_after'] = port.foreground(after)
                report['foreground_preserved'] = foreground_preserved(report, before, after)
                original = set(before['all_tab_ids'])
                report['new_tab_candidates'] = [row['tab_id'] for row in after['session_tabs']
                                                if row['tab_id'] not in original]
        except (OSError, RuntimeError, ValueError, KeyError):
            pass
    finally:
        record_stage('total', started)
        atomic_json(output, report)
    return report


def portal_entry(service, account, output, *, case_id, tab_id, name, navigate):
    port = NativeSessions(service, case_id)
    output = Path(output)
    if output.exists():
        raise ValueError('保留原门户回执，不再次派发')
    started = time.monotonic()
    before = port.inventory()
    foreground = port.foreground(before)
    subset = port.subinventory(before, tab_id)
    from finance_page_contracts import portal_contract
    contract = portal_contract(name)
    landing = contract['origin'] + contract['entry']['landing_path']
    rows = port.inspect(subset, account)
    if len(rows) != 1:
        raise ValueError('须指定本次原生盘点中的财务门户标签')
    row = rows[0]
    read_landing = not navigate and row['path'] == landing
    if not read_landing and (row['page_type'] != 'finance-portal' or row['path'] != PORTAL):
        raise ValueError('须指定实际门户或待只读回查的目标模块标签')
    if row.get('identity_verified') and row['userid'] != account.userid:
        raise ValueError('当前页面账号与本案不同')
    if navigate:
        protected, unbound, _ = pending_protections(service, case_id)
        if (unbound or tab_id in protected or row.get('foreground') or row.get('loading')
                or row.get('frozen') or row.get('discarded')):
            raise ValueError('原标签受保护或仍在加载')
    report = {'ok': False, 'state': 'navigation_intent' if navigate else 'inspection_intent',
              'entry': name, 'tab_id': tab_id, 'silent': True, 'system_write': False,
              'foreground_before': foreground, 'tab_id_namespace': before.get('tab_id_namespace')}
    atomic_json(output, report)
    begin = time.monotonic()
    try:
        if read_landing:
            verified = row.get('identity_verified') and row['userid'] == account.userid and (
                name != '智能报销' or row['reusable'])
            report.update(state='ready' if verified else 'target_account_or_backend_unverified',
                          landing_path=landing, verified_userid=account.userid if verified else None)
        else:
            report.update(port.portal(before, row, account, name, navigate=navigate))
        after = port.inventory()
        report['foreground_after'] = port.foreground(after)
        report['foreground_preserved'] = foreground_preserved(report, before, after)
        report['ok'] = (before['epoch'] == after['epoch'] and report['foreground_preserved']
                        and report['state'] == ('ready' if navigate or read_landing else 'portal_entry_available'))
        if not report['foreground_preserved']:
            report['state'] = 'foreground_changed'
    finally:
        report['timing_seconds'] = {'portal_reentry': round(time.monotonic()-begin, 3),
                                    'total': round(time.monotonic()-started, 3)}
        atomic_json(output, report)
    return report


# 只对不引用原页回执的读取自动选定可用标签。原页绑定的业务须在新页核实同单后再接续。
UNBOUND_READS = {'bills-list', 'invoices-list', 'recognition-list', 'invoice-inventory',
                 'approval-filters', 'approvals-list', 'staff-lookup', 'definitions'}


TAB_OPERATIONS = frozenset({'business', 'read_system', 'stage', 'invoice', 'invoice_verification',
                            'invoice_selection', 'invoice_retry', 'invoice_edit', 'expense_amount',
                            'correction', 'submission', 'pdf_export'})


def uses_browser_tab(request):
    """只在本地校验计划的PDF预览无需访问标签。其他带tab_id的财务读取也须核验。"""
    if request['operation'] == 'pdf_export' and request.get('execute') is False:
        return False
    return request['operation'] in TAB_OPERATIONS and bool(request['parameters'].get('tab_id'))


def bind_supplied_tab(service, case_id, tab_id, port=None):
    """不整理会话时，只读盘点原标签当前的命名空间和窗口，供子进程定向；标签不在则不绑定。"""
    port = port or NativeSessions(service, case_id)
    snapshot = port.inventory()
    row = next((r for r in snapshot['session_tabs'] if r['tab_id'] == tab_id), None)
    if row is None or not snapshot.get('tab_id_namespace'):
        return None
    return {'tab_id_namespace': snapshot['tab_id_namespace'], 'bound_without_tidy': True}, {'tab_id': tab_id, 'window_id': row['window_id']}


def before_finance_job(service, request, folder):
    from finance_backend import mac_native_enabled
    op = request['operation']
    params = request['parameters']
    action = params.get('action') or params.get('mode') or params.get('stage')
    supplied = params.get('tab_id')
    if not (sys.platform == 'win32' or mac_native_enabled()) or os.environ.get('REIMBURSEMENT_REGISTERED_SESSION'):
        return request, None
    access_ensure = op == 'access' and not supplied and request['execute'] and action in (None, 'ensure')
    if not access_ensure and (not supplied or op not in TAB_OPERATIONS):
        return request, None
    case = request['case_id']
    if (action and any(word in action for word in ('recover', 'resume', 'readback', 'confirm'))
            or any(value for key, value in params.items() if key.endswith(('job_id', 'artifact_id')))):
        # 原任务恢复与独立回读不整理会话、不换页，只沿原标签定向。
        return request, (bind_supplied_tab(service, case, supplied) if mac_native_enabled() else None)
    _, paths = service.resolve(case)
    if (paths['state'].parent/'pending_write.json').exists():
        return request, (bind_supplied_tab(service, case, supplied) if mac_native_enabled() else None)
    expected = request.get('account_userid') or params.get('expected_userid')
    if not expected and not service.account_context(case):
        return request, None
    account = target_account(service, case, expected)
    allow_rebind = access_ensure or op == 'business' and action in UNBOUND_READS
    receipt = tidy(service, account, folder/'session-preflight.json', case_id=case, if_needed=True,
                   keep_tab=None if allow_rebind else supplied)
    if not receipt['ok']:
        raise ValueError(receipt.get('next') or '财务会话未核实，查session-preflight.json')
    tab = next((row for row in receipt['after'] if row['tab_id'] == supplied and row['reusable']
                and row['userid'] == account.userid), None)
    if tab is None:
        if not allow_rebind:
            raise ValueError('原标签已失效；查session-preflight.json并在有效标签核对本单后接续')
        tab = {'tab_id': receipt['selected_tab_id'], 'window_id': receipt['window_id']}
    actual = {**request, 'parameters': {**params, 'tab_id': tab['tab_id']}}
    return actual, (receipt, tab)
