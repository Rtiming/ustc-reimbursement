"""原建单绑定后，只读体检默认科目并留存规范和候选证据。"""
import subprocess
from pathlib import Path

from assistant_contract import APIError
from assistant_files import atomic_json, read_json
from category_intents import funding_exclusions, read_funding_profiles, validate_candidate_receipt
from finance_native_create import checked, ref
from workspace_config import standards_library


def source_profiles(service, case):
    settings = case.get('material_context', {}).get('category_intent_sources', {})
    root = settings.get('standards_root')
    if root:
        return read_funding_profiles(service, root)
    roots = []
    try:
        roots.append(standards_library(service.root))
    except APIError as error:
        if error.code != 'installation_required':
            raise
    for authorized in service.material_roots:
        roots.extend([authorized/'ledger'/'standards', authorized])
    libraries = [p for p in dict.fromkeys(roots)
                 if (p/'profiles').is_dir() and any(p.resolve().is_relative_to(r) for r in service.material_roots)]
    if len(libraries) > 1:
        raise ValueError('有多份已授权规范库，须为本案明确standards_root')
    return read_funding_profiles(service, libraries[0]) if libraries else []


def alerts(data, form, profiles):
    validate_candidate_receipt(data, form)
    codes = {entry['code'] for entry in form.get('funding', [])}
    warnings = []
    for group in data['groups']:
        current = group['current']
        candidates = group['candidates']
        selected = [r for r in candidates if r['t.select_flag'] == '已选']
        if not group.get('candidates_unavailable') and (
                len(selected) != 1 or selected[0]['t.jj_subj'] != current['subject']
                or selected[0]['t.jj_subjname'] != current['subject_name']):
            raise ValueError('默认科目和候选已选科目不一致')
        project = current['project']
        if project and project not in codes:
            continue
        if not project and len(codes) != 1:
            continue
        policy_project = project or next(iter(codes))
        excluded = list(funding_exclusions(profiles, form['case_id'], policy_project, current['subject_name']))
        if not excluded:
            continue
        alternatives = [{'subject': row['t.jj_subj'], 'subject_name': row['t.jj_subjname']}
                        for row in candidates if row['t.select_flag'] != '已选'
                        and not list(funding_exclusions(profiles, form['case_id'],
                                                        policy_project, row['t.jj_subjname']))]
        warning = {'code': 'funding_category_excluded', 'group_key': current['group_key'],
                   'group': current['group'], 'subject_name': current['subject_name'],
                   'funding_code': policy_project, 'funding_basis': 'native_group' if project else 'planned_single_funding',
                   'rules': excluded, 'candidates': alternatives,
                   'next': '由owner按D0004声明实际费用，再走categories plan'}
        if group.get('candidates_unavailable'):
            warning['candidates_unavailable'] = group['candidates_unavailable']
        warnings.append(warning)
    return warnings


def read_defaults(service, form, userid, tab, directory, environment):
    import json
    from finance_business_api import category_candidate_input
    from finance_http import source
    from finance_native_create import ROOT, frozen
    from registered_page_owner import RegisteredPageOwner
    from platform_runtime import private_path

    config = category_candidate_input(form, userid, tab, health=True)
    frozen(directory/'input.json', config)
    path = directory/'inspect.js'
    code = '(async()=>{'+source('categories')+';return await reimbursementCategoriesCandidates('+json.dumps(
        config, ensure_ascii=False)+');})()'
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        private_path(path)
        stream.write(code)
    output = directory/'candidates.json'
    RegisteredPageOwner.before_child_dispatch(tab)
    completed = subprocess.run([service.python, str(ROOT/'tools/edge_runtime.py'), str(path),
                                '--output', str(output), '--tab-id', tab, '--operation-kind', 'read', '--quiet'],
                               cwd=ROOT, env=environment, capture_output=True, text=True, timeout=100)
    if completed.returncode or not output.is_file():
        raise ValueError('默认科目同单只读未完成，参见候选回执' if output.is_file() else
                         '默认科目读取未取得财务桥回执')
    wrapper = read_json(output)
    if (wrapper.get('phase') != 'script_completed' or wrapper.get('tab_id') != tab
            or wrapper.get('operation_kind') != 'read'
            or wrapper.get('script') != str(path.resolve())
            or wrapper.get('source_sha256') != ref(path)['sha256']):
        raise ValueError('默认科目只读回执与本次派发不符')
    return wrapper['result'], output


def after_bind(service, paths, serial, job_id, environment):
    from platform_runtime import private_path
    state = read_json(paths['state'])
    form = read_json(paths['form'])
    if (serial != state.get('serial') or serial != form.get('serial')
            or state.get('status') != 'draft_created_readback'
            or not state.get('creation_readback') or not form.get('funding')):
        return
    directory = paths['state'].parent/'receipts'/('default-category-'+job_id)
    summary = {'case_id': form['case_id'], 'serial': serial,
               'schema': 'ustc-default-category-health-v1', 'binding': state['creation_readback'],
               'system_write': False}
    try:
        sources = source_profiles(service, read_json(paths['case']))
        if not sources:
            return
        creation = checked(state['creation_readback'])
        original = checked(creation['input'])
        if (creation['verification'].get('serial') != serial
                or creation['verification'].get('independent_http_readback') is not True
                or original['case_id'] != form['case_id']):
            raise ValueError('体检须与原建单的归属回读一致')
        userid, tab = original['expected_userid'], original['tab_id']
        directory.mkdir(parents=True, mode=0o700)
        private_path(directory)
        with service.mutex(form['case_id'], wait=3, browser=True):
            data, receipt = read_defaults(service, form, userid, tab, directory, environment)
        warnings = alerts(data, {**form, 'expected_userid': userid}, [p for p, _ in sources])
        summary.update(status='complete', warnings=warnings, source=ref(receipt),
                       profiles=[{'profile_id': p['profile_id'], 'sha256': digest} for p, digest in sources])
    except (APIError, OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as error:
        # 体检失败不回退已经独立核对并完成的单号绑定。
        summary.update(status='unavailable', reason=str(error))
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory/'health.json'
    atomic_json(path, summary)
    atomic_json(paths['state'], {**state, 'default_category_health': ref(path)})


def overview_health(paths):
    state = read_json(paths['state'])
    source = state.get('default_category_health')
    if not source:
        return {}
    try:
        health = checked(source)
        if any(health.get(key) != state.get(key) for key in ('case_id', 'serial')) or health['binding'] != state.get('creation_readback'):
            raise ValueError('默认科目体检不属于当前绑定')
    except (OSError, ValueError, KeyError, TypeError):
        return {'default_category_check': {'status': 'unavailable', 'reason': '建单科目体检回执无法核验'}}
    if health['status'] != 'complete':
        return {'default_category_check': {'status': health['status'], 'reason': health['reason'], 'receipt': source}}
    if not health['warnings']:
        return {}
    return {'default_category_warnings': health['warnings'], 'default_category_check': {'receipt': source, 'historical': True}}
