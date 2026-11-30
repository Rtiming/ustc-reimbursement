"""只读复核本人在原财务标签完成的二次验证。"""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys

from finance_backend import mac_native_enabled, mac_target, transport_identity
from finance_auth_transport import bridge_status


CHALLENGES = {'challenge_required', 'owner_interaction_required'}
STATES = {'owner_login_pending', 'original_tab_loading', 'finance_home',
          'finance_loading', 'ready', 'original_page_unverified'}
OBSERVATION_ERRORS = (ValueError, RuntimeError, OSError, subprocess.SubprocessError, KeyError, TypeError)


def observe_original_tab(tab, binding=None):
    """读取原生标签状态，绑定首次观察时的浏览器实例和窗口。"""
    if not isinstance(tab, str) or not re.fullmatch('[0-9]+', tab):
        raise ValueError('original_tab_required')
    mac = mac_native_enabled()
    if not mac and sys.platform != 'win32':
        raise ValueError('native_browser_required')
    status = bridge_status()
    epoch = status.get('epoch')
    if (not status.get('ready') or status.get('synthetic_profile') or
            not isinstance(epoch, str) or not re.fullmatch('[a-f0-9]{32}', epoch)):
        raise ValueError('original_browser_unavailable')
    identity = sha256(epoch.encode('ascii')).hexdigest()
    args = {'action': 'observe-login', 'tab_id': tab, 'expected_epoch': epoch}
    if binding is not None:
        if binding['browser_instance_sha256'] != identity:
            raise ValueError('original_browser_changed')
        args['expected_window_id'] = binding['window_id']
    if mac:
        from mac_edge_bridge import _request
        window = mac_target()['expected_window_id']
        if binding is not None and binding['window_id'] != window:
            raise ValueError('original_window_changed')
        args['expected_window_id'] = window
        raw = _request('portal-access', args, timeout=15, current=status)
    else:
        from windows_edge_bridge import request
        raw = request('portal-access', args)

    reply = json.loads(raw)
    if (not isinstance(reply, dict) or reply.get('tab_id') != tab or
            not isinstance(reply.get('window_id'), str) or not re.fullmatch('[0-9]+', reply['window_id']) or
            reply.get('state') not in STATES or reply.get('login_verified') is not (reply['state'] == 'ready') or
            ('expected_window_id' in args and reply['window_id'] != args['expected_window_id'])):
        raise ValueError('invalid_owner_observation')
    state = {'state': reply['state'], 'login_verified': reply['login_verified']}
    browser = {'window_id': reply['window_id'], 'browser_instance_sha256': identity}
    return state, browser


def bind_owner_challenge(tab, observation):
    """在可验证的挑战回执中登记原始浏览器，保留旧扩展已有的本人验证流程。"""
    if observation.get('state') not in CHALLENGES:
        return observation
    try:
        surface, binding = observe_original_tab(str(tab))
    except OBSERVATION_ERRORS:
        return observation
    if surface['state'] == 'owner_login_pending':
        return {**observation, 'owner_verification': binding}
    return observation


def original_challenge(receipt, case_id, tab, original_request):
    if not isinstance(receipt, dict):
        raise ValueError('original_challenge_required')
    observed = receipt.get('result')
    if (receipt.get('request_id') != original_request or receipt.get('tab_id') != tab or
            receipt.get('case_id', case_id) != case_id or not isinstance(observed, dict) or
            observed.get('state') not in CHALLENGES or not isinstance(receipt.get('browser_transport'), dict)):
        raise ValueError('original_challenge_required')
    binding = observed.get('owner_verification')
    if (not isinstance(binding, dict) or set(binding) != {'window_id', 'browser_instance_sha256'} or
            not isinstance(binding['window_id'], str) or not re.fullmatch('[0-9]+', binding['window_id']) or
            not isinstance(binding['browser_instance_sha256'], str) or
            not re.fullmatch('[a-f0-9]{64}', binding['browser_instance_sha256'])):
        raise ValueError('original_browser_binding_missing')
    return binding


def command(service, request, params, output):
    from assistant_contract import APIError
    tab = params.get('tab_id')
    if (request['execute'] or set(params) != {'action', 'job_id', 'artifact_id', 'tab_id'} or
            not isinstance(tab, str) or not re.fullmatch('[0-9]+', tab)):
        raise APIError('owner_verification_arguments', '本人验证复核须原登录 job、artifact 和原标签，execute=false')
    case = request['case_id']
    folder = service.job_folder(case, params['job_id'])
    source = service.artifact(case, params['job_id'], params['artifact_id'])
    original = json.loads((folder / 'request.json').read_text(encoding='utf-8'))
    settings = original.get('parameters') if isinstance(original, dict) else None
    if (not isinstance(settings, dict) or source != folder / 'output.json' or original.get('case_id') != case or
            original.get('operation') != 'access' or original.get('execute') is not True or
            settings.get('action') not in {None, 'ensure'} or settings.get('tab_id') not in (None, tab)):
        raise APIError('owner_verification_source', '只能复核本案原 access ensure 登录回执和标签')
    try:
        metadata = json.loads((folder / 'status.json').read_text(encoding='utf-8'))
        digest = next(row['sha256'] for row in metadata['artifacts'] if row['artifact_id'] == params['artifact_id'])
        raw = source.read_bytes()
        if sha256(raw).hexdigest() != digest:
            raise ValueError('source_changed')
        original_challenge(json.loads(raw), case, tab, original['request_id'])
    except (ValueError, KeyError, TypeError, StopIteration) as exc:
        raise APIError('owner_verification_source', '原回执缺少可核对的本人验证、窗口或请求绑定') from exc
    return [service.python, str(Path(__file__).resolve()), '--case-id', case, '--tab-id', tab,
            '--original-request-id', original['request_id'], '--source', str(source),
            '--source-sha', digest, '--output', str(output)]


def resume(args):
    raw = args.source.read_bytes()
    if sha256(raw).hexdigest() != args.source_sha:
        raise ValueError('source_changed')
    receipt = json.loads(raw)
    binding = original_challenge(receipt, args.case_id, args.tab_id, args.original_request_id)
    if receipt['browser_transport'] != transport_identity():
        raise ValueError('original_browser_changed')
    from edge_runtime import browser_lock
    with browser_lock():
        current, _ = observe_original_tab(args.tab_id, binding)
    return {**current, 'case_id': args.case_id, 'tab_id': args.tab_id, 'original_request_id': args.original_request_id,
            'source_sha256': args.source_sha, 'credential_accessed': False, 'login_submitted': False, 'system_write': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('case-id', 'tab-id', 'original-request-id', 'source-sha'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    try:
        value = resume(args)
    except OBSERVATION_ERRORS:
        value = {'state': 'original_login_unavailable', 'login_verified': False, 'credential_accessed': False,
                 'login_submitted': False, 'system_write': False}
    from windows_edge_bridge import atomic_private
    atomic_private(args.output, value, exclusive=True)
    print(json.dumps(value, ensure_ascii=True))
    return 2 if value['state'] == 'original_login_unavailable' else 0


if __name__ == '__main__':
    raise SystemExit(main())
