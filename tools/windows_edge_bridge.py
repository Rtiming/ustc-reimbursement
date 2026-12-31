"""Windows Edge Native Messaging适配器；只使用本机已授权扩展，不启动浏览器。"""
import errno
import hashlib
import json
import math
import re
import os
from pathlib import Path
import sys
import time
import uuid

from platform_runtime import private_path, is_private_path, process_alive, runtime_local

ROOT = Path(__file__).resolve().parents[1]
STATE = runtime_local(ROOT) / 'edge-bridge'
HOST_NAME = 'cn.edu.ustc.reimbursement'
MAX_REQUEST = 800_000


class BridgeUnavailable(RuntimeError):
    code = 'windows_bridge_unavailable'


def atomic_private(path, value, *, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    private_path(path.parent)
    temporary = path.with_name('.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            private_path(temporary)
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        if exclusive:
            # 同卷硬链接的目标排他创建，不能覆盖另一个请求/意图。
            os.link(temporary, path)
            temporary.unlink()
        else:
            # Windows读者短暂持有旧状态文件时会拒绝替换；接续同一份已冻结字节，
            # 不能让状态轮询终止主机，也不重建请求或再次派发业务。
            deadline = time.monotonic() + 1 if sys.platform == 'win32' else 0
            while True:
                try:
                    os.replace(temporary, path)
                    break
                except PermissionError as error:
                    if (sys.platform != 'win32' or getattr(error, 'winerror', None) not in {5, 32, 33}
                            or time.monotonic() >= deadline):
                        raise
                    time.sleep(.01)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_status_snapshot(directory):
    # Windows 原子替换期间 open 可能只带 errno=EACCES。仅重读状态，每次重新核权。
    path = Path(directory) / 'status.json'
    for attempt in range(5):
        try:
            if not is_private_path(path) or not is_private_path(directory):
                raise BridgeUnavailable('Windows财务桥运行目录权限不符；未读取或派发浏览器动作')
            return json.loads(path.read_text(encoding='utf-8'))
        except PermissionError as error:
            code = getattr(error, 'winerror', None)
            busy = code in {5, 32, 33} or (code is None and error.errno == errno.EACCES)
            if sys.platform != 'win32' or not busy or attempt == 4:
                raise
            time.sleep(.01)


def status(*, state=None):
    directory = STATE if state is None else Path(state)
    path = directory / 'status.json'
    if not path.is_file():
        return {'ready': False, 'reason': 'extension_not_connected', 'system_write': False}
    value = read_status_snapshot(directory)
    alive = process_alive(value.get('host_pid'))
    installed = json.loads((directory/'installation.json').read_text(encoding='utf-8'))
    identity = value.get('build_sha256') == installed.get('build_sha256') and value.get('extension_id') == installed.get('extension_id')
    ready = identity and value.get('connected') is True and alive is True and 0 <= time.time() - value.get('heartbeat', 0) < 60
    return {**value, 'ready': ready, 'reason': None if ready else 'extension_build_mismatch' if not identity else 'extension_disconnected', 'system_write': False}


RESCUE_OPERATIONS = frozenset({'ping', 'tab-close', 'reload', 'page-read'})


def request(operation, arguments=None, *, timeout=20, state=None, request_id=None):
    if operation not in {'inventory', 'evaluate', 'validate-tab', 'create-page', 'tab-origin', 'smoke',
                         'ping', 'tab-close', 'tidy-close-tab', 'reload', 'page-read','create-finance-window','wake-finance-tab','relocate-finance-tab','show-verification','show-approver-verification','portal-access','portal-open-entry'}:
        raise ValueError('未支持的Windows财务桥操作')
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 20:
        raise ValueError('单次传输timeout须为0至20秒之间的有限正数')
    directory = STATE if state is None else Path(state)
    current = status() if state is None else status(state=directory)
    if not current['ready']:
        raise BridgeUnavailable('Windows财务扩展未连接；先安装/启用本项目扩展，工具不会启动浏览器或切换前台')
    if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r'[a-f0-9]{32}', request_id)):
        raise ValueError('原生请求ID须为32位小写十六进制')
    request_id = request_id or uuid.uuid4().hex
    request_path = directory / 'requests' / (request_id + '.json')
    existing = request_path.exists()
    if current.get('active_request_id') and operation not in RESCUE_OPERATIONS and not existing:
        raise BridgeUnavailable('Windows财务桥仍在等待原请求；不排队重放：' + str(current['active_request_id']))
    if current.get('synthetic_profile') and operation not in {'inventory', 'smoke'}:
        raise BridgeUnavailable('合成测试profile不接受真实财务动作；使用本机本人已登录的浏览器')
    packet = {'schema': 'ustc-native-edge-v1', 'id': request_id, 'epoch': current['epoch'],
              'operation': operation, 'arguments': arguments or {}, 'created_at': time.time(),
              'expires_at': time.time() + timeout}
    if len(json.dumps(packet, ensure_ascii=False).encode('utf-8')) > MAX_REQUEST:
        raise ValueError('单次浏览器脚本超过Native Messaging预算；未派发，不截断执行')
    if existing:
        if not is_private_path(request_path):
            raise BridgeUnavailable('原生请求权限改变；保留原任务')
        original = json.loads(request_path.read_text(encoding='utf-8'))
        if any(original.get(k) != packet[k] for k in ('schema', 'id', 'epoch', 'operation', 'arguments')):
            raise BridgeUnavailable('原请求身份、连接或参数不同；不重新派发')
        # 只轮询原响应；不改原截止时间、不覆盖原意图，不再排入第二份请求。
    else:
        atomic_private(request_path, packet, exclusive=True)
    deadline = time.monotonic() + timeout
    output = directory / 'responses' / (request_id + '.json')
    while time.monotonic() < deadline:
        if output.exists():
            if not is_private_path(output):
                raise BridgeUnavailable('Windows财务桥响应权限不符；保留原请求')
            reply = json.loads(output.read_text(encoding='utf-8'))
            late = output.with_name(output.stem + '.late.json')
            if reply.get('error_code') == 'request_stalled' and late.exists():
                if not is_private_path(late):
                    raise BridgeUnavailable('原生迟到回执权限不符')
                reply = json.loads(late.read_text(encoding='utf-8'))
            if reply.get('id') != request_id or reply.get('epoch') != current['epoch']:
                raise BridgeUnavailable('Windows财务桥响应身份不一致；保留原请求')
            if reply.get('ok') is not True:
                # 扩展错误不能包含注入的源代码、登录密码或页面正文。
                raise BridgeUnavailable('Windows财务桥拒绝/失败：' + str(reply.get('error_code', 'native_error')))
            return reply['result']
        time.sleep(min(.04, max(0, deadline - time.monotonic())))
    raise TimeoutError('Windows财务桥timeout；原请求已保留，不重新派发写入：' + request_id)


def observe_foreground():
    """Read the foreground window in this process's desktop session."""
    import ctypes
    from ctypes import wintypes as wt
    user = ctypes.WinDLL('user32', use_last_error=True)
    user.GetForegroundWindow.restype = wt.HWND
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    hwnd, pid = user.GetForegroundWindow(), wt.DWORD()
    if not hwnd or not user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or not pid.value:
        return None
    return {'hwnd': int(hwnd), 'pid': pid.value}


def inventory():
    value = request('inventory')
    # New hosts observe from Edge's desktop. Older hosts supported local desktop callers.
    observation = value.pop('host_foreground') if 'host_foreground' in value else observe_foreground()
    if not isinstance(observation, dict) or not all(
        type(observation.get(key)) is int and observation[key] > 0 for key in ('hwnd', 'pid')
    ):
        raise BridgeUnavailable('Windows前台身份不可核对；未执行页面操作')
    return {**value, 'frontmost_bundle_id': 'windows-hwnd-' + str(observation['hwnd']),
            'frontmost_process_id': observation['pid'],
            'observed_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}


def tab_origin(tab_id):
    return request('tab-origin', {'tab_id': str(tab_id)})


def portal_access(tab_id, action):
    if action not in {'inspect', 'upgrade'}:
        raise ValueError('未知的财务门户操作；进入子系统用portal_open_entry另开标签')
    result = request('portal-access', {'tab_id': str(tab_id), 'action': action})
    if not isinstance(result, str):
        raise BridgeUnavailable('财务门户回执格式错误')
    return result


def portal_open_entry(tab_id, entry, *, expected_userid=None, expected_window_id=None, expected_epoch=None, timeout=20):
    """门户标签不导航：由扩展核对门户入口后在同窗口另开后台标签，返回新标签身份。"""
    arguments = {'tab_id': str(tab_id), 'entry': entry}
    if expected_userid is not None:
        arguments['expected_userid'] = expected_userid
    if expected_window_id is not None:
        arguments.update(expected_window_id=expected_window_id, expected_epoch=expected_epoch)
    result = request('portal-open-entry', arguments, timeout=timeout)
    if not isinstance(result, str):
        raise BridgeUnavailable('门户另开入口回执格式错误')
    return result


def evaluate(source, tab_id=None, *, timeout=20, access=False, expected_window_id=None, expected_epoch=None):
    if os.environ.get('REIMBURSEMENT_EDGE_TAB_NAMESPACE') and expected_window_id is None:
        # 已登记整批流程的工作页绑定：经原生主机核对同一连接身份后执行固定源码。
        from native_finance_bridge import evaluate as native_evaluate
        from finance_backend import native_target
        return native_evaluate(source, tab_id, timeout=timeout, access=access, **native_target())
    if tab_id is not None and (not isinstance(tab_id, (str, int)) or not str(tab_id).isdigit()):
        raise ValueError('须明确合法数字标签ID')
    arguments = {'tab_id': str(tab_id) if tab_id is not None else None,
                 'source': source, 'scope': 'access' if access else 'finance'}
    if expected_window_id is not None:
        arguments.update(expected_window_id=expected_window_id, expected_epoch=expected_epoch)
    result = request('evaluate', arguments, timeout=timeout)
    if not isinstance(result, str):
        raise BridgeUnavailable('Windows财务桥返回值不是原生字符串')
    return result


def list_tabs(*, access=False):
    tabs = inventory()['tabs']
    return [t['tab_id'] for t in tabs if access or t['path'] == 'https://cwzh.ustc.edu.cn/YBX/main.jsp']


def validate_tab(tab_id, foreground=False):
    if foreground:
        raise BridgeUnavailable('既有标签常规校验不切前台；开页和PDF导出须走各自明确授权的开关')
    arguments = {'tab_id': str(tab_id)}
    if os.environ.get('REIMBURSEMENT_EDGE_TAB_NAMESPACE'):
        from registered_bridge import target_binding
        current, target = target_binding(tab_id, os.environ['REIMBURSEMENT_EDGE_TAB_NAMESPACE'],
                                         os.environ.get('REIMBURSEMENT_EDGE_WINDOW_ID'))
        arguments.update(target, expected_epoch=current['epoch'])
    return request('validate-tab', arguments)
