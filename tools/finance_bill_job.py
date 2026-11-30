"""批量导出的统一任务层适配：JSON/MCP入口在这里校验参数，任务执行时转成工具命令行。

任务层按案件管理任务目录和请求号，case_id只作锚点；账号由expected_userid明确，与页面不符就停。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

from assistant_api import APIError, AssistantService, PROJECT, atomic_json, read_json
from edge_runtime import file_lock
from finance_bill_batch import main as run_tool
from material_intake import reject_links

ACTIONS = ('export', 'pending')
SCOPES = ('self', 'project', 'all')
DATE = re.compile(r'\d{4}-\d{2}-\d{2}')
SUCCESS_CODES = (0, 3)


def validate(service, *, action='export', with_invoices=False, since=None, until=None, serials=None, limit=None,
             scope='all', refresh=False, output_root=None, expected_userid=None):
    if action not in ACTIONS:
        raise APIError('bill_batch_action', 'action只支持export或pending')
    if type(with_invoices) is not bool or type(refresh) is not bool:
        raise APIError('bill_batch_flags', 'with_invoices和refresh须为布尔值')
    if not isinstance(expected_userid, str) or not re.fullmatch(r'[A-Za-z0-9]{2,40}', expected_userid):
        raise APIError('bill_batch_identity', '须明确本次财务账号expected_userid，不继承旧案人员')
    for name, value in (('since', since), ('until', until)):
        if value is not None and not (isinstance(value, str) and DATE.fullmatch(value)):
            raise APIError('bill_batch_date', name + '须为YYYY-MM-DD')
    if serials is not None and (not isinstance(serials, list) or not serials or len(serials) > 500
                                or any(not isinstance(s, str) or not s.isdigit() for s in serials) or len(set(serials)) != len(serials)):
        raise APIError('bill_batch_serials', 'serials须为不重复的数字单号列表，最多500个')
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 500):
        raise APIError('bill_batch_limit', 'limit须为1至500的整数')
    if scope not in SCOPES:
        raise APIError('bill_batch_scope', 'scope只支持self、project或all')
    if action == 'pending' and any([with_invoices, since, until, serials, limit, refresh]):
        raise APIError('bill_batch_pending_options', '挂单清单只接受scope，导出选项不适用')
    if not isinstance(output_root, str) or not Path(output_root).is_absolute():
        raise APIError('bill_batch_output_root', 'output_root须是明确的绝对路径')
    reject_links(Path(output_root))
    root = Path(output_root).resolve()
    if not any(root.is_relative_to(p) for p in service.material_roots):
        raise APIError('bill_batch_output_root', '输出目录必须位于授权材料根内')
    return {'action': action, 'with_invoices': with_invoices, 'since': since, 'until': until, 'serials': serials, 'limit': limit,
            'scope': scope, 'refresh': refresh, 'output_root': str(root), 'expected_userid': expected_userid}


def tool_arguments(params):
    arguments = [params['action'], '--output-root', params['output_root'], '--expected-userid', params['expected_userid'], '--wait-login', '0']
    if params['action'] == 'pending':
        return arguments + ['--scope', params['scope']]
    if params['with_invoices']:
        arguments.append('--with-invoices')
    if params['refresh']:
        arguments.append('--refresh')
    for flag, value in (('--since', params['since']), ('--until', params['until']),
                        ('--serials', ','.join(params['serials']) if params['serials'] else None),
                        ('--limit', str(params['limit']) if params['limit'] else None)):
        if value:
            arguments += [flag, value]
    return arguments


def preview(params):
    return {'ok': True, 'state': 'bill_batch_preview', 'parameters': params, 'browser_accessed': False, 'system_write_requested': False,
            'note': '只校验了参数；execute=true才连接已登录的财务页，导出会累加学校打印次数'}


def command(service, request, folder):
    validate(service, **request['parameters'])
    return [service.python, str(PROJECT / 'tools/finance_bill_job.py'), '--request', str(folder / 'request.json')]


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--request', required=True, type=Path)
    args = parser.parse_args()
    request = read_json(args.request)
    service = AssistantService(request['workspace'], request['material_roots'], request['python'])
    params = validate(service, **request['parameters'])
    output = args.request.parent / 'output.json'
    if not request['execute']:
        atomic_json(output, preview(params))
        return 0
    with file_lock(service.root / '.local/workflow-orchestrator.lock'):
        code = run_tool(tool_arguments(params))
    report = read_json(Path(params['output_root']) / '.状态' / '最近结果.json')
    atomic_json(output, {'ok': code in SUCCESS_CODES, 'state': report['status'], 'run_report': report, 'outputs': report.get('outputs', {})})
    print(json.dumps({'ok': code in SUCCESS_CODES, 'state': report['status'], 'summary': report.get('summary')}, ensure_ascii=False))
    return 0 if code in SUCCESS_CODES else 2


if __name__ == '__main__':
    raise SystemExit(main())
