"""把一次正式报销JSON请求交给登记的设备，沿用目标机的案件、登录和任务恢复。"""
from __future__ import annotations

import ipaddress
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shlex
import subprocess
import sys

from assistant_contract import JSON_METHODS


def read_request(path: Path):
    raw = sys.stdin.buffer.read() if path == Path('-') else path.read_bytes()
    return json.loads(raw.decode('utf-8-sig'))


def mac_wifi_route(address: str) -> tuple[str, str]:
    route = subprocess.run(['/sbin/route', '-n', 'get', '-inet', address], capture_output=True, timeout=5)
    fields = {}
    for line in route.stdout.decode('utf-8', errors='replace').splitlines():
        name, separator, value = line.partition(':')
        if separator:
            fields[name.strip()] = value.strip()
    interface = fields.get('interface', '')
    flags = set(fields.get('flags', '').strip('<>').split(','))
    if (route.returncode or not re.fullmatch(r'[a-zA-Z][a-zA-Z0-9]*', interface) or
            'UP' not in flags or flags & {'GATEWAY', 'REJECT', 'BLACKHOLE', 'LOCAL'}):
        raise ValueError('macOS到登记地址没有直连路由')
    ports = subprocess.run(['/usr/sbin/networksetup', '-listallhardwareports'], capture_output=True, timeout=5)
    wifi_ports = re.findall(r'^Hardware Port: (?:Wi-Fi|AirPort)\r?\nDevice: (\S+)',
                            ports.stdout.decode('utf-8', errors='replace'), re.M)
    if ports.returncode or interface not in wifi_ports:
        raise ValueError('macOS到登记地址的路由未使用Wi-Fi网卡')
    source = subprocess.run(['/usr/sbin/ipconfig', 'getifaddr', interface], capture_output=True, timeout=5)
    if source.returncode:
        raise ValueError('无法取得macOS无线网卡的IPv4地址')
    return interface, str(ipaddress.IPv4Address(source.stdout.decode().strip()))


def wifi_route(address: str) -> tuple[str, str]:
    address = str(ipaddress.IPv4Address(address))
    if sys.platform == 'darwin':
        return mac_wifi_route(address)
    if not sys.platform.startswith('linux'):
        raise ValueError('Wi-Fi路由检测需要Linux或macOS控制端')
    check = subprocess.run(['ip', '-j', '-4', 'route', 'get', address], capture_output=True, timeout=5)
    routes = json.loads(check.stdout) if check.returncode == 0 else []
    if len(routes) != 1 or not isinstance(routes[0], dict):
        raise ValueError('无法确认目标的IPv4路由')
    route = routes[0]
    interface = route.get('dev', '')
    if (not interface or '/' in interface or route.get('gateway') or
            not (Path('/sys/class/net') / interface / 'wireless').is_dir()):
        raise ValueError('到登记地址的路由未使用直连Wi-Fi网卡')
    return interface, str(ipaddress.IPv4Address(route['prefsrc']))


def check_peer_wifi(peer: str, address: str):
    # 已授权的Tailnet身份仍绑定原地址；只接受当前直达登记局域网端点的探测结果。
    check = subprocess.run(['tailscale', 'ping', '--c=3', '--timeout=2s', peer],
                           capture_output=True, timeout=10)
    direct = re.search(rb'\bvia ' + re.escape(address.encode('ascii')) + rb':\d+ in ',
                       check.stdout)
    if check.returncode != 0 or not direct:
        raise ValueError('未确认Tailnet直达登记的Wi-Fi局域网端点')


def browser_arguments(binding: dict | None, target: str) -> list[str]:
    if binding is None:
        return []
    if target != 'mac' or not isinstance(binding, dict):
        raise ValueError('显式浏览器绑定仅支持Mac执行端')
    if set(binding) != {'backend', 'tab_namespace', 'window_id'}:
        raise ValueError('浏览器绑定需要backend、tab_namespace和window_id')
    backend, namespace, window = (binding[key] for key in ('backend', 'tab_namespace', 'window_id'))
    if backend == 'edge_applescript' and namespace is None and window is None:
        return ['--browser-backend', backend]
    if (backend != 'edge_native_messaging' or not isinstance(namespace, str) or
            not re.fullmatch(r'edge-native-messaging:[a-p]{32}:[0-9a-f]{32}', namespace) or
            not isinstance(window, str) or not re.fullmatch(r'[0-9]{1,20}', window)):
        raise ValueError('Mac后台调用须提供同次inventory的完整namespace及window_id')
    return ['--browser-backend', backend, '--tab-namespace', namespace, '--window-id', window]


def ssh_command(profile: dict, target: str, *, via_mac=False, windows_receiver: Path | None = None,
                browser_binding: dict | None = None):
    browser_args = browser_arguments(browser_binding, 'windows' if via_mac else target)
    host = profile['host']
    # 命令、设备及路径只取本机配置；请求参数只走标准输入。
    if not isinstance(host, str) or not re.fullmatch(r'(?:[\w.][\w.-]*@)?[\w][\w.-]*', host):
        raise ValueError('SSH目标须为已登记的主机或用户@主机')
    root = profile.get('tool_root', '')
    if not isinstance(root, str) or any(ord(char) < 32 for char in root):
        raise ValueError('工具目录无效')
    if windows_receiver is not None and (target != 'windows' or profile.get('route') != 'wifi'):
        raise ValueError('Windows业务接收端需要登记直连Wi-Fi地址')
    if target == 'windows':
        path = PureWindowsPath(root)
        if (not path.is_absolute() or not re.fullmatch(r'[A-Za-z]:', path.drive) or
                '..' in path.parts or any(char in root for char in '"&|<>^%!$()\x60')):
            raise ValueError('Windows远程工具目录须为本机盘符下的绝对路径，不能含上级目录或命令行特殊字符'
                             '（如 &、%、括号）。可使用中文和空格，例如 D:/本机工具/报销')
        launcher = path / 'tools' / 'reimbursement.cmd'
        command = f'cmd.exe /d /s /c ""{launcher}" call --input -"'
    elif target == 'mac':
        path = PurePosixPath(root)
        if not path.is_absolute() or '..' in path.parts:
            raise ValueError('Mac工具目录须为绝对路径')
        # 已部署的Mac版本也可直接通过设备文件读取stdin。
        args = ' remote windows --windows-receiver --input -' if via_mac else ' call --input /dev/stdin'
        command = shlex.join(['bash', str(path / 'tools' / 'reimbursement.sh'), *browser_args]) + args
    else:
        raise ValueError('目标只支持windows或mac')
    argv = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
            '-o', 'UpdateHostKeys=no', '-o', 'ForwardAgent=no', '-o', 'ClearAllForwardings=yes',
            '-o', 'ControlPath=none', '-o', 'ConnectionAttempts=1', '-o', 'ConnectTimeout=8',
            '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3']
    route = profile.get('route', 'ssh')
    metadata = {'target': target, 'route': route}
    if browser_binding is not None:
        metadata['browser_binding'] = dict(browser_binding)
    if route in ('wifi', 'tailnet-wifi'):
        address = str(ipaddress.IPv4Address(profile['wifi_ipv4']))
        alias = profile['host_key_alias']
        if not isinstance(alias, str) or not re.fullmatch(r'[\w][\w.-]*', alias):
            raise ValueError('Wi-Fi需要已核对的SSH主机密钥别名')
        interface, source = wifi_route(address)
        argv += ['-4', '-o', 'ProxyCommand=none', '-o', 'ProxyJump=none', '-o', f'HostKeyAlias={alias}']
        if route == 'tailnet-wifi':
            peer = str(ipaddress.IPv4Address(profile['tailnet_ipv4']))
            check_peer_wifi(peer, address)
            argv += ['-o', f'Hostname={peer}']
        else:
            argv += ['-o', f'Hostname={address}', '-b', source]
        metadata['interface'] = interface
    elif route != 'ssh':
        raise ValueError('route须为wifi、tailnet-wifi或ssh')
    if windows_receiver is not None:
        # 此连接仅投递正式call请求；独立配对文件限定身份与服务端主机指纹。
        argv += ['-F', '/dev/null', '-o', 'IdentityAgent=none', '-o', 'IdentitiesOnly=yes', '-o', 'IdentityFile=none',
                 '-o', 'PreferredAuthentications=publickey', '-i', str(windows_receiver / 'identity'),
                 '-o', 'GlobalKnownHostsFile=/dev/null',
                 '-o', 'UserKnownHostsFile="' + str(windows_receiver / 'known_hosts') + '"']
    return [*argv, '--', host, command], metadata


def call_remote(config: Path, target: str, request: dict, timeout: int | None = None,
                *, windows_receiver=False, browser_binding: dict | None = None) -> tuple[dict, int]:
    info = {'target': target}

    def failure(code, detail, *, unknown=False):
        state = 'result_unknown' if unknown else 'not_dispatched'
        return {'ok': False, 'error_code': code, 'error': detail, 'remote_execution': {**info, 'state': state}}, 2

    if (not isinstance(request, dict) or not isinstance(request.get('method'), str) or
            request['method'] not in JSON_METHODS or not isinstance(request.get('params', {}), dict)):
        return failure('invalid_request', '需要正式报销method及对象类型的params')
    if timeout is not None and (type(timeout) is not int or timeout < 1):
        return failure('invalid_request', '等待回执的秒数须为正整数')
    try:
        browser_arguments(browser_binding, target)
    except ValueError as exc:
        return failure('invalid_request', str(exc))
    info['method'] = request['method']
    for key in ('case_id', 'job_id', 'request_id'):
        value = request.get('params', {}).get(key)
        if isinstance(value, str):
            info[key] = value
    pairing = config.parent / 'windows-reimbursement' if windows_receiver else None
    if windows_receiver:
        info['leg'] = 'mac_to_windows'
        if target != 'windows' or sys.platform != 'darwin':
            return failure('invalid_request', '此业务接收入口从Mac向Windows调用')
        if not config.is_file():
            return failure('windows_receiver_unpaired', 'Mac尚未登记Windows报销接收端')
    if not config.is_file():
        return failure('remote_profile_missing', f'请先登记本机目标配置 {config}')
    try:
        profiles = json.loads(config.read_text(encoding='utf-8-sig'))
        profile = profiles[target]
        if not isinstance(profile, dict):
            raise ValueError('执行端配置须为对象')
        via_mac = profile.get('route') == 'mac-wifi'
        if via_mac:
            if target != 'windows' or windows_receiver:
                raise ValueError('mac-wifi只支持从控制端经Mac调用Windows')
            mac = dict(profiles['mac'])
            if mac.get('route') not in ('wifi', 'tailnet-wifi'):
                raise ValueError('经Mac调用Windows需要登记第一段Wi-Fi路由')
            if 'mac_tool_root' in profile:
                mac['tool_root'] = profile['mac_tool_root']
            info.update(route='mac-wifi', via='mac', leg='controller_to_mac')
            argv, hop = ssh_command(mac, 'mac', via_mac=True)
            transport = {'target': target, 'route': 'mac-wifi', 'via': 'mac', 'via_interface': hop['interface']}
        else:
            argv, transport = ssh_command(profile, target, windows_receiver=pairing,
                                          browser_binding=browser_binding)
        info.update(transport)
        if pairing is not None:
            missing = [label for name, label in [('identity', '报销专用身份'), ('known_hosts', '主机指纹')]
                       if not (pairing / name).is_file()]
            if '@' not in profile['host']:
                missing.append('Windows业务账号')
            if missing:
                return failure('windows_receiver_unpaired', 'Mac尚待登记' + '、'.join(missing))
        payload = json.dumps(request, ensure_ascii=False, allow_nan=False).encode('utf-8')
    except (KeyError, OSError, TypeError, ValueError, subprocess.TimeoutExpired) as exc:
        return failure('remote_configuration_error', str(exc))

    recovery = '未取得目标设备的完整业务回执。请在同一设备按原案件、请求号或任务号核对，再决定下一步。'
    try:
        process = subprocess.run(argv, input=payload, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return failure('remote_timeout', recovery, unknown=True)
    except OSError as exc:
        return failure('ssh_launch_failed', str(exc))
    if process.returncode == 255:
        diagnostics = process.stderr.decode('utf-8', errors='replace').lower()
        if 'permission denied (publickey' in diagnostics:
            return failure('ssh_authentication_failed', '目标设备拒绝当前SSH公钥，报销请求未执行')
        if 'host key verification failed' in diagnostics or 'remote host identification has changed' in diagnostics:
            return failure('ssh_host_key_rejected', '目标设备的SSH主机身份未通过核对')
        if re.search(r'connect to host .* port \d+: connection timed out', diagnostics):
            return failure('ssh_connect_timeout', '连接目标设备的SSH端口超时，报销请求未执行')
        if ('could not resolve hostname' in diagnostics or
                re.search(r'connect to host .* port \d+: (connection refused|no route to host|network is unreachable)', diagnostics)):
            return failure('ssh_connection_failed', '未建立到目标设备的SSH连接')
        return failure('ssh_disconnected', recovery, unknown=True)
    try:
        result = json.loads(process.stdout.decode('utf-8-sig'))
        # result等旧接口以任务status表达状态；保留目标CLI对业务成功和退出码的解释。
        if not isinstance(result, dict) or not result:
            raise ValueError('无业务回执')
    except ValueError:
        return failure('invalid_remote_receipt', recovery, unknown=True)
    if via_mac:
        inner = result.get('remote_execution')
        if (not isinstance(inner, dict) or inner.get('target') != 'windows' or
                inner.get('method') != request['method'] or
                inner.get('state') not in ('response_received', 'not_dispatched', 'result_unknown')):
            return failure('invalid_remote_receipt', recovery, unknown=True)
        platform = result.get('platform')
        if inner['state'] == 'response_received' and (
                inner.get('route') != 'wifi' or not inner.get('interface') or
                (request['method'] == 'capabilities' and result.get('ok') and
                 (not isinstance(platform, dict) or platform.get('os') != 'win32'))):
            return failure('invalid_remote_receipt', recovery, unknown=True)
        result['remote_execution'] = {**inner, **info, 'leg': 'mac_to_windows', 'state': inner['state']}
        return result, process.returncode
    result['remote_execution'] = {**info, 'state': 'response_received', 'exit_code': process.returncode}
    return result, process.returncode
