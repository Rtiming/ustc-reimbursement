"""项目内助手接口：固定业务操作、显式案件、版本检查和可恢复后台任务。

本模块仅使用标准库。MCP和本地JSON调用共用它，不向模型开放shell或JS执行。
"""
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from finance_backend import mac_native_enabled
from assistant_contract import APIError, DOCS, CASE_PROFILES
from workspace_config import resolve_material_roots

from operator_support import bundle, init_case, stamp
from run_case import STAGES
from validate_config import money
from platform_runtime import background_popen_kwargs, private_path, process_alive
from assistant_worker_launch import launch_worker, WorkerLaunchUnknown
from assistant_files import atomic_json, read_json
from assistant_invoice_commands import InvoiceCommandMixin
from workflow_report import attach_job

PROJECT = Path(__file__).resolve().parents[1]
if str(PROJECT) not in sys.path: sys.path.insert(0, str(PROJECT))
# 只折叠各入口已声明的默认值；目标、顺序、execute和非默认值仍属于不同意图。
REQUEST_DEFAULTS = {
    'check': {'hashes': True}, 'scan': {'invoices': True},
    'stage': {'tab_id': None,'noop_only':False},
    'invoice': {'start': 0, 'count': 10, 'tab_id': None},
    'read_system': {'mode': 'readback', 'job_id': None, 'artifact_id': None},
    'record_result': {'serial': None, 'outcome': None, 'note': ''},
    'activity': {'check_only': True, 'allow_incomplete': False},
    'correction': {'tab_id': None, 'group': '', 'key': '', 'kind': '', 'job_id': None, 'artifact_id': None},
    'submission': {'tab_id': None,'job_id':None,'artifact_id':None},
    'access': {'tab_id': None, 'action': None, 'job_id': None, 'artifact_id': None},
    'invoice_verification': dict.fromkeys(['invoice_numbers', 'view', 'job_id', 'artifact_id', 'operation_key', 'grid', 'expected_userid']),
    'invoice_sources': {'invoice_numbers': None},
    'pdf_export': {'silent': True},
    'invoice_edit': {'job_id': None, 'artifact_id': None, 'inspection_job_id': None, 'inspection_artifact_id': None},
    'expense_amount': dict.fromkeys(['source_job_id', 'source_artifact_id', 'job_id', 'artifact_id','claims_path','group_key']),
    'invoice_selection': dict.fromkeys(['source_job_id', 'source_artifact_id', 'audit_refs', 'selectors', 'mode', 'grid', 'serial',
        'expected_userid', 'expected_before_guids', 'snapshot_job_id', 'snapshot_artifact_id', 'preview_job_id', 'preview_artifact_id', 'job_id', 'artifact_id']),
    'invoice_retry': dict.fromkeys(['expected_userid', 'grid', 'target_guids', 'target_filecodes', 'planned_action', 'targets',
        'source_job_id', 'source_artifact_id', 'pool_job_id', 'pool_artifact_id', 'recognition_job_id', 'recognition_artifact_id',
        'inspection_job_id', 'inspection_artifact_id', 'plan_job_id', 'plan_artifact_id', 'receipt_job_id', 'receipt_artifact_id', 'job_id', 'artifact_id']),
}


def canonical_request(operation, parameters, execute):
    if not isinstance(parameters, dict) or not isinstance(execute, bool):
        raise APIError('invalid_arguments', '参数须为对象，execute须为布尔值')
    defaults = REQUEST_DEFAULTS.get(operation, {})
    normalized = {key: copy.deepcopy(value) for key, value in parameters.items()
                  if key not in defaults or type(value) is not type(defaults[key]) or value != defaults[key]}
    if operation == 'access' and normalized.get('action') == ('ensure' if execute else 'check'):
        normalized.pop('action')
    # full_control的缺省值随案件变化；显式silent=true不能在归一化时丢失。
    return {'operation': operation, 'parameters': normalized, 'execute': execute}


def request_fingerprint(request):
    return hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def masked(data, _key='', _materials=False, _registered_paths=frozenset()):
    """银行卡/普通文本继续遮罩；声明的材料路径和规范业务标识可无损回读。"""
    if isinstance(data, dict):
        result = {k: masked(v, k, _materials or k in ['materials', 'original_files'], _registered_paths) for k, v in data.items()}
        name, path = data.get('name'), data.get('path')
        chain = data.get('source_chain')
        member = chain[-1] if isinstance(chain, list) and chain else chain
        declared_names = {Path(value).name for value in [path, member] if isinstance(value, str)}
        if _materials and isinstance(name, str) and name in declared_names and Path(name).suffix.lower() in ['.pdf', '.ofd', '.png', '.jpg', '.jpeg', '.webp', '.zip', '.doc', '.docx', '.xls', '.xlsx', '.csv', '.txt', '.md']:
            result['name'] = name
        return result
    if isinstance(data, list): return [masked(v, _key, _materials, _registered_paths) for v in data]
    if isinstance(data, str):
        if _key == 'path' and data in _registered_paths:
            return data
        # overview → update_case 的材料数组必须保持原样，不能修改日期式文件名。
        if _materials and _key in ['path', 'filename', 'source_chain', 'source_file', 'source_path', 'source_archive']:
            return data
        if (_key.endswith('sha256') or _key == 'filename_sha256_candidate') and re.fullmatch(r'[a-fA-F0-9]{64}', data):
            return data
        # 乐观锁版本必须能从 overview 原样传回 update_case。
        if _key in ['revision', 'expected_revision'] and re.fullmatch(r'[a-fA-F0-9]{64}', data):
            return data
        if _key == 'operation_key' and re.fullmatch(r'op_[a-f0-9]{20}', data):
            return data
        if _key == 'job_id' and re.fullmatch(r'j_[a-f0-9]{24}', data):
            return data
        if _key in ['guid', 'native_guid', 'native_main_guid', 't.tk_guid', 't.tk_mainguid', 'file_code', 't.filesequcode'] and re.fullmatch(r'[a-fA-F0-9]{32}', data):
            return data
        if _key in ['tax_id', 'buyer_tax_id', 'seller_tax_id', 'expected_tax_id'] and re.fullmatch(r'(?:[A-Za-z0-9]{15}|[A-Za-z0-9]{18}|[A-Za-z0-9]{20})', data):
            return data
        if _key in ['invoice_number', 'invoice_number_candidates', 'invoice_numbers'] and re.fullmatch(r'[0-9]{20}', data):
            return data
        return re.sub(r'(?<!\d)(\d{6})(\d{6,9})(\d{4})(?!\d)', lambda m: m[1]+'*'*len(m[2])+m[3], data)
    return data


def merge(old, patch):
    out = copy.deepcopy(old)
    for k, v in patch.items():
        out[k] = merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else copy.deepcopy(v)
    return out


class AssistantService(InvoiceCommandMixin):
    def __init__(self, workspace=PROJECT, material_roots=None, python=None, runtime_context=None):
        self.root = Path(workspace).resolve()
        self.python = str(python or sys.executable)
        self.runtime_context = runtime_context
        self.material_roots = resolve_material_roots(self.root, material_roots)
        self.jobs = self.root/'.local/assistant_jobs'

    @staticmethod
    def case_id(value):
        if not isinstance(value, str) or not re.fullmatch(r'[a-z][a-z0-9_-]{1,63}', value):
            raise APIError('invalid_case_id', '案件标识为2至64位小写字母、数字、下划线或短横线，以字母开头')
        return value

    def resolve(self, case_id):
        self.case_id(case_id)
        p = self.root/'cases'/case_id/'operator.json'
        default = self.root/'data/operator_default.json'
        if default.exists() and read_json(default).get('case_id') == case_id: p = default
        if not p.is_file(): raise APIError('case_not_found', '案件不存在；先cases列出或new_case建立空案')
        if not p.resolve().is_relative_to(self.root): raise APIError('path_escape', '案件入口不能指向项目外')
        b, paths = bundle(p)
        if b['case_id'] != case_id or any(not x.is_relative_to(p.parent.resolve()) for x in paths.values()):
            raise APIError('case_mismatch', '案件标识或资料路径不匹配')
        if any(read_json(x).get('case_id') != case_id for x in paths.values()):
            raise APIError('case_mismatch', '四份案件资料的case_id必须一致')
        return p, paths

    def account_context(self, case_id):
        from finance_account import case_account
        operator,paths=self.resolve(case_id)
        return case_account(self.root,read_json(operator),read_json(paths['case']),read_json(paths['form']))

    def revision(self, case_id):
        p, paths = self.resolve(case_id)
        h = hashlib.sha256(p.read_bytes())
        for key in ['case', 'form', 'invoices', 'state']: h.update(paths[key].read_bytes())
        return h.hexdigest()

    @contextmanager
    def mutex(self, case_id, wait=0, browser=False):
        self.case_id(case_id)
        folder = self.root/'.local/assistant_locks'
        folder.mkdir(parents=True, exist_ok=True)
        lock = folder/('browser.lock' if browser else 'case-'+case_id+'.lock')
        lock_id = uuid.uuid4().hex
        deadline = time.monotonic()+wait
        while True:
            try:
                with lock.open('x', encoding='utf-8') as f:
                    private_path(lock)
                    json.dump({'pid': os.getpid(), 'lock_id': lock_id, 'started_at_utc': stamp()}, f)
                break
            except FileExistsError:
                if time.monotonic() >= deadline:
                    raise APIError('case_busy', '此案已有操作持有锁；先查任务结果。进程异常遗留锁须按接口手册核对，不自动删除')
                time.sleep(0.1)
        try: yield
        finally:
            try:
                current = read_json(lock)
            except (OSError, ValueError):
                current = None
            # 无法证明子树结束时保留锁；也不能删除已被另一持有者替换的锁。
            if isinstance(current, dict) and current.get('lock_id') == lock_id and current.get('retain_for_recovery') is not True:
                lock.unlink(missing_ok=True)

    def cases(self):
        paths = [self.root/'data/operator_default.json', *sorted((self.root/'cases').glob('*/operator.json'))]
        rows, seen = [], set()
        for p in paths:
            if not p.exists(): continue
            c = read_json(p).get('case_id')
            if c in seen: continue
            _, files = self.resolve(c)
            form, state = read_json(files['form']), read_json(files['state'])
            case_record=read_json(files['case'])
            title = case_record.get('description')
            rows.append({'case_id': c, 'title': title if isinstance(title, str) else c,
                         'serial': form.get('serial'), 'amount': form.get('amount'), 'status': state.get('status'),
                         **({'role':'account_inbox'} if case_record.get('material_context',{}).get('account_inbox') is True else {})})
            seen.add(c)
        return {'ok': True, 'cases': rows, 'system_write': False}

    def active_jobs(self, case_id):
        rows = []
        for p in (self.jobs/case_id).glob('*/status.json'):
            r = read_json(p)
            if r['status'] in ['queued', 'running']: rows.append({'job_id': p.parent.name, 'status': r['status']})
        return rows

    def overview(self, case_id, include_parameters=False):
        from reimburse import overview
        p, paths = self.resolve(case_id)
        from finance_execution_mode import validate_mode
        execution_mode=validate_mode(read_json(paths['case']).get('material_context',{}).get('execution_mode'),case_id)
        if read_json(paths['case']).get('material_context', {}).get('workflow_entry'):
            from registered_inputs import load_definition
            cfg, index, auth, definition = load_definition(self, case_id)
            if read_json(paths['form']).get('serial'):
                raise APIError('registered_batch_serial', '批次导航入口不能同时冒充一张财务单')
            result = {'ok':True, 'case_id':case_id, 'role':'registered_batch', 'serial':None,
                      'revision':self.revision(case_id), 'api_version':1, 'system_write':False,
                      'document_count':len(read_json(index)['documents']), 'definition':str(definition),
                      'input_index':str(index), 'financial_state':'read_each_document_not_batch_root',
                      'next_action':{'tool':'parameter_cli', 'arguments':['workflow','--case-id',case_id],
                                     'reason':'本案是批次入口；按登记资料查看状态，再明确选择填单或准备待批'}}
            result['execution_mode']=execution_mode
            if include_parameters: result['parameters'] = {k:read_json(paths[k]) for k in ['case','form']}
            return masked(result)
        r = overview(p)
        from finance_category_health import overview_health
        r.update(overview_health(paths))
        r['execution_mode']=execution_mode
        r.update(ok=True, revision=self.revision(case_id), active_jobs=self.active_jobs(case_id), api_version=1)
        r['input_validation'] = self.input_validation(paths)
        from validate_config import stage_readiness
        r['module_readiness'] = stage_readiness(read_json(paths['form']), paths['form'])
        verified = r['operator_verified_stages']
        if r['serial'] and r['counts']['invoices'] and r['recommended_stage']:
            ready = [stage for stage, row in r['module_readiness'].items()
                     if row['input_ready'] and stage not in verified]
            if ready:
                r['recommended_stage'] = ready[0]
        if include_parameters: r['parameters'] = {k: read_json(paths[k]) for k in ['case', 'form']}
        if r['active_jobs']: r['next_action'] = {'tool': 'reimbursement_result', 'reason': '先查正在执行的任务，不启动第二个操作'}
        elif r['unverified_write']:
            pending=r['unverified_write']
            if pending.get('verification',{}).get('schema') == 'ustc-native-stage-v1':
                from finance_native_stage import READ_DOMAINS, interface_recovery_plan
                stage=pending['verification']['stage']
                original_plan=read_json(Path(pending['verification']['prepare_receipt'])).get('result',{})
                own_reader=stage=='categories'or stage in {'funding','expenses'}and bool(original_plan.get('original',{}).get('implicit_default'))
                r['next_action'] = {'tool':'reimbursement_business','action':stage+'-prepare'if own_reader else'bill-read',
                    **({}if own_reader else{'domain':READ_DOMAINS[stage]}),
                    'reason':'先确认原保存脚本已结束（未知时recover原marker）；再独立HTTP回读并record_result。旧页不可用按interface_recovery换页核原单，不重发stage'}
                r['interface_recovery'] = interface_recovery_plan(
                    pending, read_json(Path(pending['verification']['input'])), own_reader=own_reader)
            elif pending.get('verification',{}).get('schema')in {'ustc-native-student-remuneration-v1','ustc-native-workflow-v1','ustc-native-invoice-split-v1'}:
                schema=pending['verification']['schema'];tool,action=('reimbursement_access','remuneration-recover')if schema=='ustc-native-student-remuneration-v1'else('reimbursement_submission','workflow-recover')if schema=='ustc-native-workflow-v1'else('reimbursement_correction','recover')
                r['next_action']={'tool':tool,'action':action,'job_id':Path(pending['output_directory']).name,'reason':'只恢复原marker并取得保存后的完整独立HTTP回读；不重发原写入。建单须bind-serial，流程区分staged/saved，最终本人同意和短信由本人操作'}
            elif pending.get('verification',{}).get('schema') == 'ustc-native-submission-options-v1':
                original = read_json(Path(pending['verification']['input']))
                if 'effective_options' in original:
                    r['next_action'] = {'tool': 'reimbursement_read_system', 'mode': 'recover',
                                        'job_id': Path(pending['output_directory']).name,
                                        'reason': '引用原选项任务output.json，只取原保存标记及独立回读，再登记核对'}
                else:
                    r['next_action'] = {'tool': 'reimbursement_read_system', 'mode': 'readback', 'reason': r['do_next']}
            elif pending.get('verification',{}).get('schema')=='ustc-native-invoice-amount-v1':
                r['next_action']={'tool':'reimbursement_expense_amount','action':'recover',
                    'job_id':Path(pending['output_directory']).name,
                    'reason':'先读原金额初始化/保存marker并独立HTTP核逐票持久值；不重发open/save，分配分支未完成不清pending'}
            elif pending.get('verification',{}).get('schema')=='ustc-native-http-upload-v1':
                r['next_action']={'tool':'reimbursement_business','action':'invoice-inventory',
                    'reason':'先按原上传job恢复未知marker；原保存结束后新发完整票池及识别明细，逐文件核filecode/来源SHA后ack-write，不重传'}
                source=Path(pending['verification']['input']).parent
                saved=Path(pending['verification']['save_receipt'])
                if saved.is_file() and not (source/'recognition-continuation.json').exists():
                    receipt=read_json(saved);body=receipt.get('result',{})
                    if receipt.get('phase')=='script_completed' and body.get('ok')is True and body.get('phase')=='save_accepted':
                        r['next_action']={'tool':'reimbursement_invoice','action':'upload-recognize','job_id':source.name,
                            'reason':'原件已保存，尚无原生识别接续意图；核当前账号/tab后接续原批次识别，不上传或再次保存。之后完整独立库存回读并ack-write'}
            else:r['next_action'] = {'tool': 'reimbursement_read_system', 'mode': 'readback', 'reason': r['do_next']}
        elif r['known_state'] == 'correction_saved_await_resubmission': r['next_action'] = {'tool': 'reimbursement_read_system', 'mode': 'status', 'reason': r['do_next']}
        elif r['known_state'] == 'submitted_to_approval': r['next_action'] = {'tool': 'reimbursement_read_system', 'mode': 'status', 'reason': '本案已进入待审批列表；先读当前状态，不重复提交。领导审批、验证码/本人后续确认和付款仍分别记录'}
        elif r['correction_in_progress']: r['next_action'] = {'tool': 'reimbursement_correction', 'action': 'check', 'reason': r['do_next']}
        elif r['workflow_started']: r['next_action'] = {'tool': 'reimbursement_check', 'reason': '已有本人审核流程；补材料和交用户审核，不重建'}
        elif (r['serial'] and r['counts']['invoices']
              and r['module_readiness'].get(r['recommended_stage'], {}).get('input_ready')
              and not any(item['field'] == 'case.decisions' for item in r['local_parameter_errors'])):
            r['next_action'] = {'tool': 'reimbursement_stage', 'stage': r['recommended_stage'],
                                'execute': False, 'reason': '本阶段本地输入已齐，先生成计划并核对原单'}
        elif r['input_overview_missing']: r['next_action'] = {'tool': 'reimbursement_update_case', 'reason': '按缺项集中补输入；revision用于防止覆盖其他人修改'}
        elif not r['input_validation']['ok']: r['next_action'] = {'tool': 'reimbursement_update_case', 'reason': r['input_validation']['error']}
        elif not r['counts']['invoices']: r['next_action'] = {'tool': 'reimbursement_scan', 'reason': '扫描一票一文件原件，再登记'}
        elif not r['serial']: r['next_action'] = {'tool': 'reimbursement_invoice', 'reason': '按workflow规程读池、上传、认证、匹配，再创建和绑定单号'}
        else: r['next_action'] = {'tool': 'reimbursement_stage', 'stage': r['recommended_stage'], 'execute': False, 'reason': '先生成本阶段计划'}
        legacy_files=sorted((paths['case'].parent/'legacy-submissions').glob('*.json'))
        if legacy_files:
            submissions = [read_json(path) for path in legacy_files]
            superseded = {record['supersedes_order_id'] for record in submissions if record.get('supersedes_order_id')}
            r['legacy_submitted_orders'] = [record for record in submissions if record['order']['order_id'] not in superseded]
            r['legacy_results_are_cached']=True
        return masked(r)

    @staticmethod
    def input_validation(paths):
        from validate_config import validate
        c = read_json(paths['form'])
        # 仅在内存提供占位单号以提前检查业务输入；不写入、不作为建单证据。
        c['serial'] = c.get('serial') or '0'
        try:
            validate(c)
            return {'ok': True, 'input_check_only': True}
        except (ValueError, KeyError, TypeError) as e:
            return {'ok': False, 'input_check_only': True, 'error': str(e)}

    def check(self, case_id, hashes=True):
        from operator_support import check
        from workspace_config import material_rules_path
        p, paths = self.resolve(case_id)
        rules=material_rules_path(self.root if(self.root/'.local/installation.json').exists()else PROJECT)
        r = check(p, hashes, rules_path=rules)
        r.update(revision=self.revision(case_id), input_validation=self.input_validation(paths), system_write=False)
        if not r['input_validation']['ok']: r['ok'] = False
        return masked(r)

    def new_case(self, case_id, profile='student_activity', title=None):
        self.case_id(case_id)
        if profile not in CASE_PROFILES: raise APIError('unsupported_profile', '未知材料profile')
        if title is not None and (not isinstance(title, str) or not 1 <= len(title.strip()) <= 160):
            raise APIError('case_title', '活动名称须为1至160字')
        with self.mutex(case_id):
            try: self.resolve(case_id)
            except APIError as e:
                if e.code != 'case_not_found': raise
            else: raise APIError('case_exists', '案件已存在，不覆盖；overview后继续办理')
            dest = self.root/'cases'/case_id
            if not dest.resolve().is_relative_to(self.root): raise APIError('path_escape', '案件目录不能指向项目外')
            r = init_case(case_id, dest, profile)
            if title is not None:
                _, files = self.resolve(case_id)
                case = read_json(files['case'])
                case['description'] = title.strip()
                atomic_json(files['case'], case)
                r['title'] = title.strip()
            r['revision'] = self.revision(case_id)
            return r

    def update_case(self, case_id, document, changes, expected_revision):
        allowed = {'form': {'amount', 'expected_userid', 'expected_invoice_count', 'native_bill_type', 'funding', 'expense_allocations', 'expense_categories', 'budget_allocation_mode', 'payments', 'basic', 'pre_review', 'contract', 'delivery', 'options', 'review'},
                   'case': {'material_context', 'materials', 'delivery', 'description', 'decisions', 'questions', 'account_id'}}
        if document not in allowed or not isinstance(changes, dict) or not changes or set(changes)-allowed[document]:
            raise APIError('invalid_patch', '只更新fields文档中的业务输入；不编辑单号、票据GUID、state或说明来源')
        if 'review' in changes and (not isinstance(changes['review'], dict) or set(changes['review'])-{'ordinary_promise_authorized'}):
            raise APIError('protected_state', 'review只允许按用户授权登记ordinary_promise_authorized，不伪造流程状态')
        with self.mutex(case_id):
            _, paths = self.resolve(case_id)
            if self.active_jobs(case_id): raise APIError('case_busy', '先等待本案任务结束再修改参数')
            if document == 'form' and (paths['state'].parent/'pending_write.json').exists():
                raise APIError('pending_write', '上次写入尚未核对，先回查再修改填报参数')
            if self.revision(case_id) != expected_revision: raise APIError('revision_conflict', '案件已被修改，重新overview后合并，不覆盖旧版本')
            if document == 'form' and (read_json(paths['form']).get('review', {}).get('workflow_started') or read_json(paths['state']).get('status')=='submitted_to_approval'):
                raise APIError('workflow_started', '已有流程，普通草稿参数接口不改当前单据；材料仍可在case中登记')
            if document=='case' and 'account_id' in changes:
                from finance_account import case_account
                operator,_=self.resolve(case_id)
                current=read_json(paths['case'])
                form=read_json(paths['form'])
                if (paths['state'].parent/'pending_write.json').exists() or (form.get('serial') and changes['account_id']!=current.get('account_id')):
                    raise APIError('account_bound','有单号或待回读任务的案件保留原账号')
                if not isinstance(changes['account_id'],str) or not changes['account_id']:
                    raise APIError('invalid_account','账号ID必须已在本机登记')
                resolved=case_account(self.root,read_json(operator),{**current,'account_id':changes['account_id']},form)
                manifest=read_json(paths['invoices'])
                if manifest.get('expected_userid') not in (None,'',resolved.userid):
                    raise APIError('account_bound','已核验票池归属另一账号')
            if document == 'form' and 'expected_userid' in changes:
                account = changes['expected_userid']
                if not isinstance(account, str) or not re.fullmatch(r'[A-Za-z0-9]{2,40}', account):
                    raise APIError('invalid_account', '本案办理账号须为2至40位英文字母或数字')
                form = read_json(paths['form'])
                manifest = read_json(paths['invoices'])
                if account != form.get('expected_userid'):
                    if form.get('expected_userid') or form.get('serial'):
                        raise APIError('account_bound', '已有案件账号或报销单号，不能更换本案办理账号')
                    if manifest.get('selected_invoices'):
                        from finance_native_create import selection
                        try:
                            selection(paths, case_id, account)
                        except (ValueError, KeyError, OSError) as exc:
                            raise APIError('account_bound', '办理账号须与本案已核验选票的原账号相同') from exc
            candidate = merge(read_json(paths[document]), changes)
            self.validate_patch(changes, document)
            if document=='case' and 'execution_mode' in candidate.get('material_context',{}):
                from finance_execution_mode import validate_mode
                validate_mode(candidate['material_context']['execution_mode'],case_id)
            before = read_json(paths[document])
            log = paths['state'].parent/'receipts'/('input_'+uuid.uuid4().hex+'.json')
            atomic_json(log, {'changed_at_utc': stamp(), 'document': document, 'before': before, 'after': candidate, 'system_write': False})
            atomic_json(paths[document], candidate)
            return {'ok': True, 'revision': self.revision(case_id), 'input_receipt': str(log), 'system_write': False, 'next': '运行check核对金额及缺件；更新输入不等于已保存系统'}

    def validate_patch(self, value, document):
        if document=='form'and 'native_bill_type'in value and (not isinstance(value['native_bill_type'],str)or value['native_bill_type']not in {'1','2'}):
            raise APIError('bill_type','原生建单类型仅支持日常1或国内差旅2；不修改已保存单据的实际类型')
        if document=='form'and 'expected_invoice_count'in value and(type(value['expected_invoice_count'])is not int or not 0<=value['expected_invoice_count']<=1000):
            raise APIError('invoice_count','预计申报票数须0至1000整数；后续仍逐原件和选票核对')
        if document == 'case':
            context = value.get('material_context', {})
            if not isinstance(context, dict):
                raise APIError('invalid_patch', 'material_context须为对象')
            if 'category_intents' in context:
                from category_intents import validate_intent_rows
                validate_intent_rows(context['category_intents'])
            if 'materials' in value:
                if not isinstance(value['materials'], list): raise APIError('invalid_patch', 'materials须为列表')
                for row in value['materials']:
                    if not isinstance(row, dict): raise APIError('invalid_patch', '材料行须为对象')
                    if row.get('path'): self.material_path(row['path'])
            return
        if 'options' in value:
            from finance_options import sourced_options
            sourced_options(value['options'], fallback_source='本案 form.options')
        if 'expense_categories' in value:
            from validate_config import validate_categories
            validate_categories(value['expense_categories'])
        if 'budget_allocation_mode' in value and value['budget_allocation_mode'] not in ['manual','system_default_single_funding']:
            raise APIError('invalid_patch','预算模式仅支持manual或system_default_single_funding')
        if 'basic' in value:
            b = value['basic']
            if not isinstance(b, dict) or set(b)-{'teacher_id', 'teacher_name', 'fields'}: raise APIError('invalid_patch', 'basic字段不在已接通目录')
            fields = b.get('fields', {})
            if not isinstance(fields, dict) or set(fields)-{'t-abst', 't-req_mobile', 't-req_tele', 't-is_have_changefee', 't-td_point', 't-cl_abst'}:
                raise APIError('invalid_patch', 'basic.fields包含未知财务字段')
            if any(not isinstance(x, str) for x in fields.values()): raise APIError('invalid_patch', '财务字段须为字符串')
        def walk(x):
            if isinstance(x, dict):
                for k, v in x.items():
                    if k in ['amount', 'search_amount']: money(v)
                    if k in ['person_id', 'teacher_id'] and not isinstance(v, str): raise APIError('invalid_patch', '工号和学号须为字符串')
                    walk(v)
            elif isinstance(x, list):
                for v in x: walk(v)
        walk(value)
        for key in ['funding', 'expense_allocations', 'payments', 'pre_review']:
            if key in value and (not isinstance(value[key], list) or any(not isinstance(x, dict) for x in value[key])):
                raise APIError('invalid_patch', key+'须为对象列表')
        if 'review' in value and not isinstance(value['review'].get('ordinary_promise_authorized'), bool):
            raise APIError('invalid_patch', '承诺授权须为布尔值，依据本案用户授权登记')

    def set_explanation(self, case_id, text, expected_revision, record_only=True, notes_xtype=None):
        if not isinstance(text, str) or not text.strip() or len(text)>30000 or not isinstance(record_only, bool):
            raise APIError('invalid_explanation', '提供完整定稿正文和布尔record_only')
        if notes_xtype is not None and (not isinstance(notes_xtype,str) or not re.fullmatch(r'([A-Za-z][A-Za-z0-9_]{1,60})&\1',notes_xtype)):
            raise APIError('invalid_explanation', 'notes_xtype须为学校确认页列出的特殊事项标识，如InvBuyCodeError&InvBuyCodeError')
        with self.mutex(case_id):
            _, paths = self.resolve(case_id)
            if self.active_jobs(case_id): raise APIError('case_busy', '先等待本案任务结束')
            if (paths['state'].parent/'pending_write.json').exists(): raise APIError('pending_write', '上次写入尚未核对，先回查再导入说明')
            if self.revision(case_id) != expected_revision: raise APIError('revision_conflict', '先重新overview再导入说明')
            form = read_json(paths['form'])
            if (form.get('review', {}).get('workflow_started') or read_json(paths['state']).get('status')=='submitted_to_approval') and not record_only:
                raise APIError('workflow_started', '已有流程的说明只留档；不能借导入说明自动安排线上修改')
            source = paths['form'].parent/'receipts'/('explanation_'+uuid.uuid4().hex+'.txt')
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(text, encoding='utf-8')
            notes = form.setdefault('explanations', {})
            canonical = text.rstrip('\r\n')
            if notes_xtype:
                # 学校按单据弹出的特殊事项各自一段说明，填在确认页“补充说明”对应栏目，不写入备注。
                notes.setdefault('general','');notes.setdefault('card_notes',[]);notes.setdefault('record_only',True)
                notes.setdefault('items',{})[notes_xtype]={'text':canonical,'source_file':str(source),'source_text_sha256':hashlib.sha256(canonical.encode()).hexdigest()}
            else:
                notes.update(general=canonical, source_file=str(source), source_text_sha256=hashlib.sha256(canonical.encode()).hexdigest(), record_only=record_only)
            atomic_json(paths['form'], form)
            return {'ok': True, 'revision': self.revision(case_id), 'source_file': str(source), 'record_only': record_only, 'system_write': False}

    def verify_invoice(self, case_id, index, invoice_numbers, note, expected_revision, pool_job_id=None, pool_artifact_id=None, native_guid=None):
        if type(index) is not int or index<0 or not isinstance(invoice_numbers, list) or not invoice_numbers or any(not isinstance(x, str) or not re.fullmatch(r'\d{8}|\d{10}|\d{20}', x) for x in invoice_numbers):
            raise APIError('invoice_candidates', 'index为从0开始的原件索引，invoice_numbers为核对过的8/20位发票号或10位财政票据号字符串列表')
        if not isinstance(note, str) or not note.strip(): raise APIError('verification_note', '记录查看原件核对了哪些字段；不修改原件')
        with self.mutex(case_id):
            _, paths = self.resolve(case_id)
            if self.active_jobs(case_id) or (paths['state'].parent/'pending_write.json').exists(): raise APIError('case_busy', '先结束任务和待回查写入')
            if self.revision(case_id)!=expected_revision: raise APIError('revision_conflict', '重新overview后核对票据')
            m = read_json(paths['invoices'])
            if m.get('serial') or m.get('draft_creation_requested'): raise APIError('claim_exists', '建单后不改原件选择依据')
            rows = m.get('original_files', [])
            if index>=len(rows): raise APIError('invoice_index', '原件索引越界')
            row = rows[index]
            if hashlib.sha256(Path(row['path']).read_bytes()).hexdigest()!=row['sha256']: raise APIError('original_changed', '原件SHA变化，先核对，不修改票据')
            previous = copy.deepcopy(row)
            row.update(invoice_number_candidates=list(dict.fromkeys(invoice_numbers)), visual_check='verified', visual_check_note=note, visual_checked_at_utc=stamp())
            if native_guid:
                if len(invoice_numbers)!=1 or not re.fullmatch(r'[0-9]{20}',invoice_numbers[0]): raise APIError('binding_number', '航空原生绑定须唯一完整20位票号')
                receipt,wrapped,origin = self._typed_case_artifact(case_id,pool_job_id,pool_artifact_id,'invoice_verification',['full-grid'])
                data=wrapped.get('result',{});parameters=origin.get('parameters',{})
                grids=[g for g in data.get('grids',[]) if str(g.get('funcno'))=='53']
                if (parameters.get('grid')!='53' or not parameters.get('expected_userid') or
                    wrapped.get('tab_id')!=parameters.get('tab_id') or data.get('ok') is not True or
                    data.get('projid')!='WF_YBX' or data.get('scopeComplete') is not True or
                    data.get('identity',{}).get('userid')!=parameters['expected_userid'] or len(grids)!=1 or
                    grids[0].get('allRecordsVisible') is not True or grids[0].get('records')!=len(grids[0].get('rows',[]))):
                    raise APIError('native_binding','航空绑定须同案、同账号的完整53票池正式回执')
                matches=[r for r in grids[0]['rows'] if r.get('t.tk_guid')==native_guid]
                if len(matches)!=1 or matches[0].get('t.tk_type') not in {'3PLANE','PLANE'} or matches[0].get('t.serial_no') or matches[0].get('t.tk_mod_flag')!='NORMAL':
                    raise APIError('native_binding', '只接受完整回读中唯一、未占用、NORMAL航空票记录')
                x = matches[0]
                row['verified_native_binding'] = {'source_sha256': row['sha256'], 'confirmed': True, 'receipt': str(receipt), 'guid': native_guid,
                    'number': invoice_numbers[0], 'type': x['t.tk_type'], 'display': x['t.tk_display_abst'],
                    'amount': x['t.tk_total_amt'].replace(',', ''), 'person_id': x['t.tk_buysno'], 'operator_check_note': note,
                    'receipt_sha256':hashlib.sha256(receipt.read_bytes()).hexdigest(),'pool_job_id':pool_job_id,
                    'pool_artifact_id':pool_artifact_id,'expected_userid':parameters['expected_userid']}
            atomic_json(paths['state'].parent/'receipts'/('invoice_review_'+uuid.uuid4().hex+'.json'), {'index': index, 'before': previous, 'after': row, 'system_write': False})
            atomic_json(paths['invoices'], m)
            return {'ok': True, 'revision': self.revision(case_id), 'index': index, 'system_write': False, 'note': '这是操作助手核对记录，不是税务认证'}

    def material_path(self, value):
        if not isinstance(value, str) or not Path(value).is_absolute(): raise APIError('invalid_material_path', '材料使用本机绝对路径')
        p = Path(value).resolve()
        if not any(p.is_relative_to(root) for root in self.material_roots): raise APIError('material_root', '材料路径不在启动时声明的material-root中')
        if not p.exists(): raise APIError('material_missing', '材料不存在：'+str(p))
        if p.is_file() and p.suffix.lower() not in ['.pdf', '.ofd', '.png', '.jpg', '.jpeg', '.webp', '.doc', '.docx', '.xlsx', '.xls', '.csv', '.txt']:
            raise APIError('material_format', '仅处理材料文件格式，不读凭据或浏览器资料')
        return p

    def search_spreadsheets(self, paths, query, exact=False, person_lookup=False, limit=30):
        from search_spreadsheets import search
        if not isinstance(paths, list) or not paths or any(not isinstance(x, str) for x in paths):
            raise APIError('invalid_material_path', 'paths须为非空绝对路径列表')
        if not isinstance(exact, bool) or not isinstance(person_lookup, bool):
            raise APIError('invalid_search', 'exact和person_lookup须为布尔值')
        files = []
        for value in paths:
            p = self.material_path(value)
            candidates = sorted(x for x in p.rglob('*') if x.is_file() and x.suffix.lower() in {'.xlsx', '.csv'} and not x.name.startswith('~$')) if p.is_dir() else [p]
            for candidate in candidates:
                checked = self.material_path(str(candidate.resolve()))
                if checked.suffix.lower() not in {'.xlsx', '.csv'}:
                    raise APIError('material_format', '助手检索入口使用xlsx或csv；旧xls须先另存xlsx')
                files.append(checked)
        result = search(files, query, exact, person_lookup, limit)
        result['system_write'] = False
        return result

    def _flow_context(self, profile, *, parsers_only=False):
        from flow_ledger import api
        configured = [Path(os.environ[key]).resolve() for key in ('FLOW_LEDGER_PROFILE', 'AI_LEDGER_PROFILE')
                      if os.environ.get(key)]
        configured.append(self.root / '.local/ai-ledger-profile.json')
        if profile is not None:
            path = Path(profile)
            if not path.is_absolute() or '..' in path.parts or path.resolve() not in configured:
                raise APIError('invalid_profile', 'profile须为服务端已配置的台账路径')
        else:
            path = next((p for p in configured if p.is_file()), configured[0])
        if not path.is_file():
            if parsers_only and profile is None:
                return {'home': PROJECT / 'data/flow_parsers'}
            raise APIError('invalid_profile', '未找到指定台账配置')
        return api.context(str(path))

    def flow_query(self, view, profile=None, month=None, category=None, person=None, limit=100):
        from flow_ledger import api
        return api.query_view(self._flow_context(profile), view, month=month or '', category=category or '',
                              person=person or '', limit=limit)

    def flow_search(self, profile=None, q='', date_from=None, date_to=None, min_amount=None, max_amount=None,
                    classification=None, category=None, account=None, channel=None, merchant=None,
                    include_duplicates=False, limit=50):
        from flow_ledger import api
        return api.search(self._flow_context(profile), q=q, date_from=date_from, date_to=date_to,
                          min_amount=min_amount, max_amount=max_amount, classification=classification,
                          category=category, account=account, channel=channel, merchant=merchant,
                          include_dup=include_duplicates, limit=limit)

    def flow_trace(self, key, profile=None):
        from flow_ledger import api
        return api.trace(self._flow_context(profile), key)

    def flow_overview(self, section='summary', profile=None, year=None, as_of=None, person=None,
                      case_id=None, fund=None, state=None, items=False):
        from flow_ledger import api
        ctx = self._flow_context(profile, parsers_only=section == 'parsers')
        if section == 'parsers':
            return {'parsers': api.list_parsers(ctx), 'system_write': False}
        if section == 'summary':
            return api.analyze(ctx, year=year or '', as_of=as_of)
        if section == 'status':
            return api.status(ctx, person=person or '', case=case_id or '', fund=fund or '',
                              state_name=state or '', level='items' if items else 'claims')
        if section == 'insights':
            return api.insights(ctx, year or '', as_of=as_of)
        if section in ('reclassify', 'school_inflows'):
            return (api.reclassify_preview if section == 'reclassify' else api.school_inflows_report)(ctx)
        report = {'audit': api.reconcile_audit, 'coverage': api.coverage_report,
                  'ai_reconcile': api.ai_reconcile_preview}[section]
        return report(ctx, as_of=as_of)

    def flow_index_query(self, action='search', profile=None, q='', ref='', entity_type=None, limit=50, max_hops=2):
        from flow_ledger import api
        ctx = self._flow_context(profile)
        if action == 'graph':
            return api.find_by_ref(ctx, ref, max_depth=max_hops)
        if action == 'evidence_audit':
            return api.audit_evidence_gaps(ctx, limit=limit)
        return api.omni_search(ctx, q, entity_types=(entity_type,) if entity_type else (), limit=limit)

    def guide(self, topic='start', language='zh'):
        from assistant_contract import DOCS_EN, GUIDE_LANGUAGES
        if topic not in DOCS: raise APIError('unknown_guide', 'topic须为'+','.join(DOCS))
        if language not in GUIDE_LANGUAGES:
            raise APIError('unknown_language', 'language must be zh or en / 语言只支持zh或en')
        if language == 'en':
            p = PROJECT / DOCS_EN[topic]
        else:
            portable = (PROJECT / 'data/distribution.json').is_file()
            p = PROJECT / ('docs/用户指南.md' if portable and topic not in {'flow', 'review', 'fields', 'intake', 'planning', 'standards', 'ocr', 'business', 'services', 'actions', 'bills', 'batch-workflow', 'configuration', 'security'} else DOCS[topic])
        return {'ok': True, 'topic': topic, 'language': language, 'path': str(p), 'text': p.read_text(encoding='utf-8'), 'system_write': False}


    def finance_feedback(self, case_id, source_job_id, serials=None, include_history=False, output_dir=None, execute=False):
        from finance_feedback import run
        return run(self, case_id, source_job_id, serials, include_history, output_dir, execute)

    def intake_review(self, case_id, intake_job_id=None, action='inspect', records=None, expected_revision=None,
                      confirmation_note=None, execute=False, offset=0, limit=50, material_id=None, page=1):
        from intake_review import run
        return run(self, case_id, intake_job_id, action, records, expected_revision, confirmation_note, execute, offset, limit, material_id, page)

    def task_view(self, case_id, job_id, wait_seconds=0):
        from task_view import run
        return run(self, case_id, job_id, wait_seconds)

    def assist(self, action='discover', group=None, operation=None, inputs=None, case_id=None,
               intent_id=None, job_id=None, confirmation=None):
        from agent_assist import run
        return run(self, action, group, operation, inputs, case_id, intent_id, job_id, confirmation)

    def case_details(self, case_id, action='inspect', values=None, expected_revision=None, confirmation_note=None, execute=False):
        from case_details import run
        return run(self,case_id,action,values,expected_revision,confirmation_note,execute)

    def case_journey(self, case_id, action='inspect', index=None):
        from case_journey import run
        return run(self,case_id,action,index)

    def finance_connection(self, action='status', expected_userid=None, tab_id=None, connection_id=None, source_job_id=None, request_id=None, execute=False):
        from finance_connection import run
        return run(self,action,expected_userid,tab_id,connection_id,source_job_id,request_id,execute)

    def material_requirements(self,case_id,action='inspect',values=None,expected_revision=None,note=None,execute=False):
        from material_requirements import run
        return run(self,case_id,action,values,expected_revision,note,execute)

    def intake_groups(self,case_id,intake_job_id,groups=None,expected_revision=None,execute=False):
        from intake_groups import run
        return run(self,case_id,intake_job_id,groups,expected_revision,execute)

    def receive_materials(self,case_id,paths,request_id,grouping='unassigned',execute=False,source_sha256=None):
        from receive_materials import run
        return run(self,case_id,paths,request_id,grouping,execute,source_sha256)

    def case_finance(self,case_id,action='inspect',connection_id=None,job_id=None,invoice_numbers=None,
                     start=0,count=1,plan_id=None,authorization_note=None,request_id=None,execute=False):
        from case_finance import run
        return run(self,case_id,action,connection_id,job_id,invoice_numbers,start,count,plan_id,authorization_note,request_id,execute)

    def approver_batch(self,action='list',connection_id=None,source_job_id=None,selected_ids=None,decision='agree',opinion=None,
                       plan_id=None,authorization_note=None,request_id=None,execute=False):
        from finance_approver_service import run
        return run(self,action,connection_id,source_job_id,selected_ids,decision,opinion,plan_id,authorization_note,request_id,execute)

    def contracts(self, action, case_id=None, tab_id=None, expected_userid=None, module=None,
                  check_id=None, field=None, classification=None, conclusion=None):
        from finance_page_contracts import check, repin
        if action=='check' and all(value is None for value in (check_id,field,classification,conclusion)):
            return check(self,case_id,tab_id,expected_userid,module)
        if action=='repin' and all(value is None for value in (case_id,tab_id,expected_userid)):
            return repin(self,module,check_id,field,classification,conclusion)
        raise APIError('invalid_input','契约动作仅接受check或repin及对应参数')

    def business(self, case_id, action, tab_id, expected_userid, request_id, domain=None, source_job_id=None, print_job_id=None, reference_serial=None, staff_query=None, notes_xtype=None):
        from finance_business_api import validate
        parameters = {'action': action, 'tab_id': tab_id, 'expected_userid': expected_userid}
        if domain is not None:
            parameters['domain'] = domain
        for key, value in [('source_job_id', source_job_id), ('print_job_id', print_job_id), ('reference_serial', reference_serial), ('staff_query',staff_query), ('notes_xtype',notes_xtype)]:
            if value is not None:
                parameters[key] = value
        validate(parameters)
        return self.enqueue(case_id, 'business', parameters, request_id, False)

    def categories(self, case_id, action, source_job_id, source_artifact_id, expected_revision, freeze=True):
        from category_intents import run
        return run(self, case_id, action, source_job_id, source_artifact_id, expected_revision, freeze)

    def print_batch(self, case_id, request_id, merge_pdf=None, finance_only=None,
                    output_root=None, sequences=None, execute=False):
        from finance_print_batch import prepare, preview
        from print_delivery import fingerprint
        _, _, _, spec = prepare(self, case_id, merge_pdf=merge_pdf, finance_only=finance_only,
                                output_root=output_root, sequences=sequences)
        params = {**spec['options'], 'output_root': spec['output_root'],
                  'sequences': sequences, 'plan_fingerprint': fingerprint(spec)}
        return self.enqueue(case_id, 'print_batch', params, request_id, execute)

    def bill_batch(self, case_id, request_id, action='export', with_invoices=False, since=None, until=None, serials=None,
                   limit=None, scope='all', refresh=False, output_root=None, expected_userid=None, execute=False):
        from finance_bill_job import validate
        params = validate(self, action=action, with_invoices=with_invoices, since=since, until=until, serials=serials, limit=limit,
                          scope=scope, refresh=refresh, output_root=output_root, expected_userid=expected_userid)
        return self.enqueue(case_id, 'bill_batch', params, request_id, execute)

    def material_review(self, action='list', workspace=None, port=8766):
        from material_review_service import run
        return run(self, action, workspace, port)

    def capabilities(self, intent='materials'):
        from assistant_guidance import capabilities
        return capabilities(intent)

    def services(self, query='', service_id=None, case_id=None, purpose='query'):
        from finance_service_catalog import route
        return route(self, query, service_id, case_id, purpose)

    def standards_read(self, library_root=None, profile_id=None, *, profile_file=None):
        from reimbursement_standards import standards_read
        if library_root is None and profile_file is None:
            # 未指定时使用安装绑定的私人规范库（旧业务工作树兼容原根目录布局）。
            from workspace_config import standards_library
            library_root = str(standards_library(self.root))
        return standards_read(self, library_root, profile_id, profile_file=profile_file)

    def standards_init(self, library_root, profile_id, title, mode='student_activity', execute=False):
        from reimbursement_standards import standards_init
        return standards_init(self, library_root, profile_id, title, mode, execute)

    def standards_add_profile(self, library_root, profile_id, title, parent_ids=None,
                              execute=False, expected_registry_sha256=None):
        from reimbursement_standards import standards_add_profile
        return standards_add_profile(self, library_root, profile_id, title, parent_ids, execute, expected_registry_sha256)

    def case_materials(self, case_id, action='inspect', values=None, expected_revision=None, confirmation_note=None, execute=False, offset=0, limit=50):
        from case_materials import run
        return run(self, case_id, action, values, expected_revision, confirmation_note, execute, offset, limit)

    def case_delivery(self,case_id,action='inspect',business_date=None,sequence=None,kind='details',include_invoice_attachments=None,plan_id=None,confirmation_note=None,execute=False):
        from case_delivery import run
        return run(self,case_id,action,business_date,sequence,kind,include_invoice_attachments,plan_id,confirmation_note,execute)

    def register_workflow(self, case_id, request, output_dir, execute=False, expected_preview_sha256=None):
        from workflow_registration import register
        return register(self, case_id, request, output_dir, execute, expected_preview_sha256)


    def workflow(self, case_id, phase='status', execute=False):
        from registered_workflow import run_registered_workflow
        return run_registered_workflow(self, case_id=case_id, phase=phase, execute=execute)


    def bridge(self, action='status', execute=False, request_id=None, expected_registration_sha256=None):
        from bridge_service import run
        return run(action=action, execute=execute, request_id=request_id,
                   expected_registration_sha256=expected_registration_sha256)

    def standards_import(self,bundle,execute=False,expected_snapshot=None):
        from standards_import import run
        return run(self,bundle,execute,expected_snapshot)


    def standards_change(self, library_root, profile_id, change, execute=False, expected_sha256=None):
        from reimbursement_standards import standards_change
        return standards_change(self, library_root, profile_id, change, execute, expected_sha256)

    def standards_select(self, library_root=None, profile_id=None, context=None, as_of=None, *, profile_file=None):
        from reimbursement_standards import standards_select
        return standards_select(self, library_root, profile_id, context, as_of, profile_file=profile_file)

    def applicant_batch(self, case_id, manifest, tab_id, request_id, execute=False):
        from applicant_http_batch import run,manifest as validate_manifest
        from registered_inputs import checked_reference
        from finance_native_create import frozen
        from edge_runtime import file_lock
        if not isinstance(execute,bool)or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}',str(request_id))or not re.fullmatch(r'\d+',str(tab_id)):raise APIError('applicant_batch_arguments','须明确原批次、tab和稳定请求号')
        validate_manifest(self,manifest,case_id)
        root=self.root/'.local/applicant_batches'/manifest['sha256'];root.mkdir(parents=True,exist_ok=True)
        c={'case_id':case_id,'manifest':manifest,'workspace':str(self.root),'material_roots':[str(x)for x in self.material_roots],'tab_id':tab_id,'execute':execute,'request_id':request_id}
        frozen(root/(request_id+('-execute'if execute else'-preview')+'-input.json'),c)
        with file_lock(root/'coordinator.lock'):
            output=root/(request_id+'-result-'+str(time.time_ns())+'.json');result=run(c,output);atomic_json(output,result);return result


    def batch_plan(self, data, export_root=None):
        from assistant_guidance import batch_plan
        return batch_plan(self, data, export_root)

    def prepare_batch(self, library_root=None, profile_id=None, context=None, as_of=None, data=None, export_root=None, *, profile_file=None):
        from assistant_guidance import prepare_batch
        return prepare_batch(self, library_root, profile_id, context, as_of, data, export_root, profile_file=profile_file)

    def prepare_batch_file(self, library_root=None, profile_id=None, context=None, as_of=None, input_path=None, output_path=None, export_root=None, *, profile_file=None):
        from assistant_guidance import prepare_batch_file
        return prepare_batch_file(self, library_root, profile_id, context, as_of, input_path, output_path, export_root, profile_file=profile_file)

    def material_intake(self, case_id, request, request_id, execute=False):
        from material_intake_service import validate_request
        self.resolve(case_id)
        business = validate_request(self, case_id, request)
        result = self.enqueue(case_id, 'material_intake', {'request': business}, request_id, execute)
        result.update(system_write=False, filesystem_action_requested=execute,
                      next='reimbursement_result读取同一材料任务；这是本机材料登记，不是财务建单')
        return result

    def ocr_status(self):
        from ocr_runtime import status
        return status(self.root)

    def material_ocr(self, case_id, request, request_id, execute=False):
        result = self.enqueue(case_id, 'material_ocr', {'action': 'run', 'request': request}, request_id, execute)
        return {**result, 'system_write': False, 'next': 'result读取OCR计划、原运行或文字证据；不转财务ack，机器文字须复核'}

    def material_ocr_resume(self, case_id, ocr_job_id, request_id):
        result = self.enqueue(case_id, 'material_ocr', {'action': 'resume', 'ocr_job_id': ocr_job_id}, request_id, True)
        return {**result, 'system_write': False, 'next': 'result读取原OCR续办状态；不重复提交计算或进行财务确认'}

    def pdf_export(self, case_id, export_plan, export_root, tab_id, expected_userid, request_id, silent=True, execute=False, resume_job_id=None, source_job_id=None):
        parameters = {'export_plan':export_plan,'export_root':export_root,'tab_id':tab_id,
                      'expected_userid':expected_userid,'silent':silent}
        if resume_job_id is not None:parameters['resume_job_id']=resume_job_id
        if source_job_id is not None:parameters['source_job_id']=source_job_id
        return self.enqueue(case_id, 'pdf_export', parameters, request_id, execute)

    def pdf_export_inspect(self, case_id, job_id):
        from finance_pdf_export import inspect_export, encoded, digest
        from reimbursement_batch_plan import safe_filename
        from reimbursement_standards import safe_path, iso_date
        folder = self.job_folder(case_id, job_id)
        request = read_json(folder/'request.json')
        if request.get('operation') != 'pdf_export' or request.get('execute') is not True:
            raise APIError('wrong_source_job', '只读检查须引用本案真实PDF导出任务，不接受其他案件/操作目录')
        status = self.result(case_id, job_id)
        if status['status'] not in ['completed','failed','unknown']:
            raise APIError('job_unfinished', '原PDF任务尚在运行，继续result，不启动第二次导出')
        artifacts = status.get('artifacts', [])
        registered_intent = False
        for name in ['intent.json','export_receipt.json','rejection_receipt.json','failure.json']:
            matching = [row for row in artifacts if row.get('name') == name]
            if name == 'intent.json':
                registered_intent = bool(matching)
            for row in matching:
                checked = self.artifact(case_id, job_id, row['artifact_id'])
                if name == 'export_receipt.json':
                    receipt = read_json(checked)
                    pdf = Path(receipt.get('pdf','')).resolve()
                    root = Path(request['parameters']['export_root']).resolve()
                    if not pdf.is_relative_to(root) or pdf.suffix.lower() != '.pdf':
                        raise APIError('path_escape', '导出回执中的PDF不属于原任务导出根')
        parameters = request['parameters']
        original = canonical_request(request['operation'], parameters, request['execute'])
        if request.get('runtime_context'):
            from worker_context import validate
            original['runtime_context'] = validate(request['runtime_context'],self.root)
        if request_fingerprint(original) != request.get('fingerprint'):
            raise APIError('request_changed', '原导出请求指纹不符，保留现场，不重放')
        plan = parameters['export_plan']
        root = Path(parameters['export_root']).resolve()
        if not any(root.is_relative_to(x) for x in self.material_roots) or plan.get('case_id') != case_id:
            raise APIError('material_root', '原导出目的地已不在当前授权范围或案件不符')
        separator=plan.get('filename_separator','_')
        if separator not in ('_',' '):raise APIError('export_separator','原导出文件名分隔无效')
        relative = iso_date(plan['business_date']).isoformat()+'/'+safe_filename(str(plan['sequence'])+separator+plan['summary'])+'.pdf'
        destination = safe_path(root, relative)
        binding = {'case_id':case_id,'serial':plan['serial'],'tab_id':parameters['tab_id'],
                   'expected_userid':parameters['expected_userid'],'plan_sha256':digest(encoded(plan)),
                   'destination':str(destination),'job_status':status['status']}
        inspected = inspect_export(folder/'pdf_export', expected_binding=binding)
        inspected['registration_status'] = 'worker_registered' if registered_intent else 'worker_incomplete'
        if not registered_intent:
            inspected.update(ok=False, status='blocked',
                             note='原worker未完成回执登记；仅提供核对后的原任务证据，不自动确认执行完成')
        return inspected

    def ledger_query(self, case_id, table='expenses', person=None, invoice_number=None, record_id=None, limit=200):
        """查询同案已登记且SHA匹配的总账快照。"""
        from reimbursement_ledger import query
        with self._ledger_snapshot(case_id) as frozen:
            return query(frozen, case_id=case_id, table=table, person=person,
                         invoice_number=invoice_number, record_id=record_id, limit=limit)

    def ledger_trace(self, case_id, person=None, expense_id=None, invoice_number=None,
                     document_id=None, page=None, limit=200):
        """按单个锚点追溯原有多对多关联；不因共享材料反推费用相同。"""
        from reimbursement_ledger_trace import trace
        with self._ledger_snapshot(case_id) as frozen:
            return trace(frozen, case_id=case_id, person=person, expense_id=expense_id,
                         invoice_number=invoice_number, document_id=document_id, page=page, limit=limit)

    @contextmanager
    def _ledger_snapshot(self, case_id):
        """两个只读入口共用已验证字节的私有副本，关闭后自动清理。"""
        _, paths = self.resolve(case_id)
        registration = read_json(paths['case']).get('material_context', {}).get('reimbursement_ledger', {})
        value = registration.get('database_path')
        digest = registration.get('database_sha256')
        if not isinstance(value, str) or not Path(value).is_absolute() or not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
            raise APIError('ledger_unregistered', '案件尚未登记总账database_path和database_sha256')
        target = Path(value).resolve()
        if not any(target.is_relative_to(root) for root in self.material_roots) or target.suffix != '.sqlite':
            raise APIError('ledger_path', '总账路径须位于声明的材料根且为SQLite快照')
        if not target.is_file() or target.stat().st_size > 256*1024*1024:
            raise APIError('ledger_missing', '总账快照缺失或超过256MiB查询边界')
        with target.open('rb') as stream:
            frozen_bytes = stream.read(256*1024*1024 + 1)
        if len(frozen_bytes) > 256*1024*1024:
            raise APIError('ledger_missing', '总账快照超过256MiB查询边界')
        if hashlib.sha256(frozen_bytes).hexdigest() != digest:
            raise APIError('ledger_changed', '总账SHA与登记不符；先核验新快照，不读漂移数据')
        # Query only the bytes just verified. A synced source may be replaced
        # after hashing; reopening it would break the registered SHA contract.
        # Close the temporary file before SQLite opens it, including on Windows.
        with tempfile.TemporaryDirectory(prefix='reimbursement-ledger-query-') as directory:
            frozen = Path(directory)/'ledger.sqlite'
            with frozen.open('xb') as stream:
                private_path(frozen)
                stream.write(frozen_bytes)
            yield frozen

    def read_taxi_itineraries(self, paths):
        from taxi_itinerary import read_itinerary
        if not isinstance(paths,list) or not 1<=len(paths)<=20:raise APIError('invalid_material_path','paths须为1至20份绝对材料路径')
        reports=[read_itinerary(self.material_path(p)) for p in paths]
        return {'ok':all(r['ok'] for r in reports),'reports':reports,'system_write':False}

    def audit_invoice_fields(self, paths, profile='none'):
        from invoice_audit import read_invoice, USTC
        if not isinstance(paths,list) or not 1<=len(paths)<=20:raise APIError('invalid_material_path','paths须为1至20份绝对材料路径')
        if profile not in ['none','ustc']:raise APIError('invalid_profile','profile使用none或ustc；基金抬头需另核对实际主体')
        reports=[read_invoice(self.material_path(p),USTC['title'] if profile=='ustc' else None,USTC['tax_id'] if profile=='ustc' else None) for p in paths]
        return {'ok':True,'reports':reports,'profile':profile,'authenticity_verified':False,'system_write':False}

    def record_invoice_verification(self, case_id, invoice_number, receipt_path, official_url, result, note):
        from invoice_audit import verification_receipt
        _, paths=self.resolve(case_id)
        report=verification_receipt(invoice_number,self.material_path(receipt_path),official_url,result,note)
        target=paths['case'].parent/'verification_receipts'/f'{invoice_number}_{report["receipt_sha256"][:16]}.json'
        with self.mutex(case_id):
            if target.exists() and read_json(target)!=report:raise APIError('receipt_conflict','同票同回执已有不同登记；保留旧登记，核对后另存新回执')
            if not target.exists():atomic_json(target,report)
        return {'ok':True,'record_path':str(target),**report}

    def invoice_verification(self, case_id, action, tab_id, request_id,
                             invoice_numbers=None, view=None, job_id=None, artifact_id=None, operation_key=None,
                             grid=None, expected_userid=None):
        """复用任务机制静默查询本账号发票；不接受前台、脚本或任意回执路径。"""
        parameters = {'action': action, 'tab_id': tab_id}
        for key, value in [('invoice_numbers', invoice_numbers), ('view', view),
                           ('job_id', job_id), ('artifact_id', artifact_id), ('operation_key', operation_key),
                           ('grid', grid), ('expected_userid', expected_userid)]:
            if value is not None:
                parameters[key] = value
        return {**self.enqueue(case_id, 'invoice_verification', parameters, request_id),
                'system_write': False, 'scope': '当前登录人可见视图；query-used仅本账号已使用池，不证明全校已报或红冲'}

    def invoice_sources(self, case_id, action, request_id, invoice_numbers=None):
        """仅从本案声明候选生成来源清单/购方字段审核，不登记已选或金额。"""
        params = {'action': action}
        if invoice_numbers is not None: params['invoice_numbers'] = invoice_numbers
        return {**self.enqueue(case_id, 'invoice_sources', params, request_id),
                'system_write': False, 'selected': False}

    def invoice_retry(self, case_id, action, tab_id, request_id, execute=False,
                      expected_userid=None, grid=None, target_guids=None, target_filecodes=None,
                      planned_action=None, targets=None, source_job_id=None, source_artifact_id=None,
                      pool_job_id=None, pool_artifact_id=None, recognition_job_id=None, recognition_artifact_id=None,
                      inspection_job_id=None, inspection_artifact_id=None, plan_job_id=None, plan_artifact_id=None,
                      receipt_job_id=None, receipt_artifact_id=None, job_id=None, artifact_id=None):
        """异常处理固定目录；先读取原生状态，稳定任务号留证，不接受路径或脚本。"""
        params = {'action': action, 'tab_id': tab_id}
        values = locals().copy()
        for key in ['expected_userid', 'grid', 'target_guids', 'target_filecodes', 'planned_action', 'targets',
                    'source_job_id', 'source_artifact_id', 'pool_job_id', 'pool_artifact_id',
                    'recognition_job_id', 'recognition_artifact_id', 'inspection_job_id', 'inspection_artifact_id',
                    'plan_job_id', 'plan_artifact_id', 'receipt_job_id', 'receipt_artifact_id', 'job_id', 'artifact_id']:
            if values[key] is not None: params[key] = values[key]
        return self.enqueue(case_id, 'invoice_retry', params, request_id, execute)

    def invoice_edit(self, case_id, action, tab_id, request_id, invoice_number, expected_userid, execute=False,
                     job_id=None, artifact_id=None, inspection_job_id=None, inspection_artifact_id=None):
        params = dict(action=action, tab_id=tab_id, invoice_number=invoice_number, expected_userid=expected_userid)
        if job_id is not None: params['job_id'] = job_id
        if artifact_id is not None: params['artifact_id'] = artifact_id
        if inspection_job_id is not None: params['inspection_job_id'] = inspection_job_id
        if inspection_artifact_id is not None: params['inspection_artifact_id'] = inspection_artifact_id
        return self.enqueue(case_id, 'invoice_edit', params, request_id, execute)

    def expense_amount(self, case_id, action, group, subject, expected_userid, tab_id, request_id, execute=False,
                       source_job_id=None, source_artifact_id=None, job_id=None, artifact_id=None,claims_path=None, group_key=None):
        params = dict(action=action, group=group, subject=subject, expected_userid=expected_userid, tab_id=tab_id)
        for key, value in [('source_job_id', source_job_id), ('source_artifact_id', source_artifact_id), ('job_id', job_id), ('artifact_id', artifact_id),('claims_path',claims_path),('group_key',group_key)]:
            if value is not None: params[key] = value
        return self.enqueue(case_id, 'expense_amount', params, request_id, execute)

    def invoice_selection(self, case_id, action, tab_id, request_id, execute=False,
                          source_job_id=None, source_artifact_id=None, audit_refs=None,
                          selectors=None, mode=None, grid=None, serial=None,
                          expected_userid=None, expected_before_guids=None,
                          snapshot_job_id=None, snapshot_artifact_id=None,
                          preview_job_id=None, preview_artifact_id=None,
                          job_id=None, artifact_id=None):
        """独立选票：默认预览，同案来源/审核/预览SHA；执行只变更勾选。"""
        params = {'action': action, 'tab_id': tab_id}
        values = locals().copy()
        for key in ['source_job_id', 'source_artifact_id', 'audit_refs', 'selectors', 'mode', 'grid', 'serial',
                    'expected_userid', 'expected_before_guids', 'snapshot_job_id', 'snapshot_artifact_id',
                    'preview_job_id', 'preview_artifact_id', 'job_id', 'artifact_id']:
            if values[key] is not None: params[key] = values[key]
        return self.enqueue(case_id, 'invoice_selection', params, request_id, execute)

    def _typed_case_artifact(self, case_id, job_id, artifact_id, operation, actions):
        if not isinstance(job_id, str) or not isinstance(artifact_id, str):
            raise APIError('invoice_source_artifact', '须引用同案result返回的job_id/artifact_id')
        path = self.artifact(case_id, job_id, artifact_id)
        request = read_json(self.job_folder(case_id, job_id)/'request.json')
        parameters = request.get('parameters') if isinstance(request, dict) else None
        if path.suffix != '.json' or not isinstance(parameters, dict) or request.get('case_id') != case_id or request.get('operation') != operation or parameters.get('action') not in actions:
            raise APIError('invoice_source_artifact', '回执须来自同案指定正式任务，不能注册任意路径或自造审核')
        data = read_json(path)
        if not isinstance(data, dict): raise APIError('invoice_source_artifact', '正式JSON回执须为对象')
        return path, data, request

    def _invoice_sources_command(self, case_id, params, output):
        action = params.get('action')
        if action not in ['manifest', 'audit']:
            raise APIError('invoice_sources_action', '来源任务只支持manifest/audit')
        numbers = params.get('invoice_numbers')
        if numbers is not None and (not isinstance(numbers, list) or not 1 <= len(numbers) <= 20 or any(not isinstance(n, str) or not re.fullmatch(r'[0-9]{20}', n) for n in numbers) or len(set(numbers)) != len(numbers)):
            raise APIError('invoice_sources_numbers', '票号须为1至20个不同的20位ASCII字符串')
        if action == 'audit' and numbers is None:
            raise APIError('invoice_sources_numbers', '审核必须指定1至20个完整票号，不默认批量OCR全部材料')
        _, paths = self.resolve(case_id)
        cmd = [self.python, str(PROJECT/'tools/case_invoice_sources.py'), action,
               '--case-file', str(paths['case']), '--case-id', case_id, '--output', str(output)]
        for root in self.material_roots: cmd += ['--material-root', str(root)]
        if numbers is not None: cmd += ['--numbers', *numbers]
        return cmd

    def _finance_surface_source(self, case_id, parameters, tab):
        """只从同案固定只读任务回执解析已观察入口；不接受路径、JS 或自造目录。"""
        job, artifact_id = parameters.get('job_id'), parameters.get('artifact_id')
        key = parameters.get('operation_key')
        if not isinstance(job, str) or not isinstance(artifact_id, str) or not isinstance(key, str) or not re.fullmatch(r'op_[a-f0-9]{20}', key):
            raise APIError('finance_surface_source', '引用同案已完成 job_id/artifact_id 及 surface 返回的 operation_key')
        source = self.artifact(case_id, job, artifact_id)
        request_path = self.job_folder(case_id, job)/'request.json'
        if source.suffix != '.json' or not request_path.is_file():
            raise APIError('finance_surface_source', '字段来源须为同案固定只读任务 JSON 回执')
        previous = read_json(request_path)
        old = previous.get('parameters') if isinstance(previous, dict) else None
        if not isinstance(old, dict) or previous.get('operation') != 'invoice_verification' or old.get('action') not in ['snapshot', 'surface', 'recover'] or old.get('tab_id') != tab:
            raise APIError('finance_surface_source', '字段来源须为同案同标签 snapshot/surface/recover 回执')
        receipt = read_json(source)
        if not isinstance(receipt, dict) or receipt.get('tab_id') != tab:
            raise APIError('finance_surface_source', '来源标签与本次 tab_id 不符')
        return source, {'job_id': job, 'artifact_id': artifact_id, 'path': str(source),
                        'sha256': hashlib.sha256(source.read_bytes()).hexdigest()}

    def enqueue(self, case_id, operation, parameters, request_id, execute=False):
        from worker_context import task_context
        with task_context(self.root,operation,self.runtime_context) as context:
            return self._enqueue(case_id,operation,parameters,request_id,execute,context)

    def _enqueue(self, case_id, operation, parameters, request_id, execute=False, runtime_context=None):
        if (self.root/'.local/maintenance-active.json').exists():raise APIError('maintenance_active','程序正在升级或回退；原资料和任务保留，完成维护后再办理')
        self.resolve(case_id)
        if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', request_id):
            raise APIError('request_id_required', 'request_id使用1至96位字母数字/点/下划线/短横线；同一意图重连重试保持相同编号')
        request = canonical_request(operation, parameters, execute)
        if runtime_context:
            request['runtime_context'] = runtime_context
        fingerprint = request_fingerprint(request)
        job_id = 'j_'+hashlib.sha256((case_id+'\0'+request_id).encode()).hexdigest()[:24]
        folder = self.jobs/case_id/job_id
        with self.mutex(case_id):
            if folder.exists():
                old = read_json(folder/'request.json')
                # 旧任务保留原字节与指纹，只按同一默认值规则比较，不重建或重跑。
                previous = canonical_request(old['operation'], old['parameters'], old['execute'])
                if old.get('runtime_context'):
                    previous['runtime_context'] = old['runtime_context']
                if request_fingerprint(previous) != fingerprint: raise APIError('request_id_conflict', '相同request_id不能更改动作或参数；新意图使用新编号')
                return {'ok': True, 'job_id': job_id, 'reused_existing_job': True, 'status': read_json(folder/'status.json')['status'], 'next': 'reimbursement_result读取原任务，不再次执行'}
            if self.active_jobs(case_id): raise APIError('case_busy', '本案有未结束任务，先result核对')
            from finance_open_draft import is_open_draft, ensure_globally_idle,pending_read_reference
            if is_open_draft(request):
                with self.mutex(case_id, browser=True):
                    a=request['parameters'];recovery=pending_read_reference(a)
                    ensure_globally_idle(self, case_id, job_id, target_tab_id=a.get('tab_id'),**({'recovery_source':recovery}if recovery else{}))
            folder.mkdir(parents=True)
            private_path(folder)
            request.update(case_id=case_id, request_id=request_id, fingerprint=fingerprint, revision=self.revision(case_id), workspace=str(self.root),
                           material_roots=list(map(str, self.material_roots)), python=self.python, queued_at_utc=stamp())
            try:
                self.command(request, folder)  # 先验证固定操作和参数，未知接口不会进入队列。
                atomic_json(folder/'request.json', request)
                atomic_json(folder/'status.json', {'status': 'queued', 'queued_at_utc': request['queued_at_utc'], 'system_result_verified': False})
                process = launch_worker(self.python, folder/'request.json', cwd=PROJECT)
                atomic_json(folder/'process.json', {'worker_pid': process.pid})
                # 服务器在线时回收自己的子进程；服务器退出不会终止独立任务。
                threading.Thread(target=process.wait, daemon=True).start()
            except Exception as e:
                atomic_json(folder/'status.json', {'status': 'unknown' if isinstance(e, WorkerLaunchUnknown) else 'failed',
                    'error': str(e), 'system_result_verified': False, 'recovery_required': isinstance(e, WorkerLaunchUnknown)})
                if not (folder/'request.json').exists():
                    atomic_json(folder/'request.json', request)
                if isinstance(e, WorkerLaunchUnknown):
                    return {'ok':False,'job_id':job_id,'case_id':case_id,'status':'unknown','recovery_required':True,
                            'system_result_verified':False,'next':'用reimbursement_result读取本任务；启动结果未知，不换请求号或重放'}
                raise
        return {'ok': True, 'job_id': job_id, 'status': 'queued', 'reused_existing_job': False, 'system_result_verified': False,
                'next': '用reimbursement_result查结果；退出助手不会重放任务。完成写入后仍需独立回读与record_result'}

    def artifact(self, case_id, job_id, artifact_id):
        folder = self.job_folder(case_id, job_id)
        status = read_json(folder/'status.json')
        if status['status'] not in ['completed', 'failed', 'unknown']: raise APIError('job_unfinished', '任务尚未结束')
        rows = status.get('artifacts', [])
        row = next((x for x in rows if x['artifact_id'] == artifact_id), None)
        if not row: raise APIError('artifact_missing', 'artifact_id须来自result列出的回执')
        p = Path(row['path']).resolve()
        _, paths = self.resolve(case_id)
        if not p.is_relative_to(folder) and not p.is_relative_to(paths['state'].parent/'receipts'):
            raise APIError('artifact_scope', '回执不属于本案任务')
        if hashlib.sha256(p.read_bytes()).hexdigest() != row['sha256']: raise APIError('artifact_changed', '回执生成后已被改动')
        return p

    def job_folder(self, case_id, job_id):
        self.resolve(case_id)
        if not isinstance(job_id, str) or not re.fullmatch(r'j_[a-f0-9]{24}', job_id): raise APIError('invalid_job_id', 'job_id须来自接口返回')
        folder = self.jobs/case_id/job_id
        if not folder.is_dir(): raise APIError('job_missing', '此案件没有该任务')
        if not folder.resolve().is_relative_to(self.jobs.resolve()): raise APIError('path_escape', '任务路径不符')
        return folder

    def result(self, case_id, job_id, artifact_id=None):
        folder = self.job_folder(case_id, job_id)
        r = read_json(folder/'status.json')
        if r['status'] in ['queued', 'running']:
            pidfile = folder/('process.json' if r['status']=='queued' else 'running.json')
            if pidfile.exists():
                try:
                    pid = read_json(pidfile).get('worker_pid')
                except FileNotFoundError:
                    pid = None
                    r = read_json(folder/'status.json')
                if type(pid) is int and pid > 0:
                    if process_alive(pid) is False:
                        # 进程可能在首次读状态后正常结束；先保留其刚写下的最终回执。
                        r = read_json(folder/'status.json')
                        if r['status'] in ['queued', 'running']:
                            r.update(status='unknown', worker_exit_observed_at_utc=stamp(), recovery_required=True,
                                     next='工作进程已退出但无最终回执；先独立回读。不要换request_id重试或删除锁')
                            # 仅登记未知，不释放运行锁或财务pending。
                            atomic_json(folder/'status.json', r)
        if artifact_id:
            p = self.artifact(case_id, job_id, artifact_id)
            r['artifact'] = read_json(p) if p.suffix=='.json' else {'path': str(p), 'format': p.suffix[1:], 'next': '文档原件在本机；DOCX用render生成页面供查看'}
        registered_paths = set()
        if r['status'] in ['completed', 'failed', 'unknown']:
            for row in r.get('artifacts', []):
                try:
                    verified = self.artifact(case_id, job_id, row.get('artifact_id'))
                except (APIError, OSError):
                    continue  # 不为无效/改变的条目放开路径；仍可按artifact_id得到明确业务错误。
                row['path'] = str(verified)
                registered_paths.add(str(verified))
        # completed只表示程序完成。原生重识别守卫也会弹确认，旧回执曾误标false；
        # 保留原回执字节，统一结果以已验证的按钮阶段明确尚需确认。
        request_path = folder/'request.json'
        request = read_json(request_path) if request_path.is_file() else {}
        if request.get('operation') == 'access':
            output = next((row for row in r.get('artifacts', []) if row.get('name') == 'output.json' and row.get('path') in registered_paths), None)
            if output:
                native = read_json(output['path'])
                if native.get('schema') == 'ustc-finance-background-plan-v1' and request.get('parameters', {}).get('action') == 'new-interface':
                    r.update(workflow_state='legacy_browser_bridge_disabled', page_opened=False,
                        next='旧助手浏览器开页方案已停用，不再派发；已有意图仅可盘点原结果，继续使用项目正式脚本')
                elif native.get('schema') == 'ustc-finance-session-capability-v1':
                    r.update(workflow_state=native.get('state'), page_opened=False, next=native.get('next'))
                elif native.get('schema') == 'ustc-finance-page-open-v2':
                    r.update(workflow_state=native.get('state'), page_opened=native.get('page_opened', False),
                        new_tab_id=native.get('new_tab_id'), quiet_verified_at_observation_points=native.get('quiet_verified_at_observation_points', False), next=native.get('next'))
                elif native.get('schema') == 'ustc-finance-page-health-v1':
                    r.update(page_health=native.get('state'), preview_ready=native.get('preview_ready', False), next=native.get('next'))
        if request.get('operation') == 'invoice_retry' and request.get('parameters', {}).get('action') in ['cleanup', 'reidentify', 'release']:
            output = next((row for row in r.get('artifacts', []) if row.get('name') == 'output.json' and row.get('path') in registered_paths), None)
            if output:
                envelope = read_json(output['path'])
                action_result = envelope.get('result', {})
                if envelope.get('phase') == 'script_completed' and action_result.get('ok') is True and action_result.get('case_id') == case_id and action_result.get('action') == request['parameters']['action'] and action_result.get('marker', {}).get('phase') in ['button_returned','awaiting_http_confirmation']:
                    r.update(needs_confirmation=True, requires_independent_readback=True,
                             next='动作仍待确认；HTTP清理或释放须新发完整inspect后confirm，再独立双库存回读及ack-write；旧界面回执须核确认弹窗，不混用来源')
        # Read only a registered, SHA-verified output. Task completion remains
        # distinct from the business result; expose adapter errors directly.
        output = next((row for row in r.get('artifacts', []) if row.get('name')=='output.json' and row.get('path') in registered_paths), None)
        if output:
            from workflow_report import native_job_problem
            envelope = read_json(output['path'])
            if request.get('operation') == 'stage' and request.get('parameters', {}).get('stage') == 'options':
                body = envelope.get('result', envelope)
                if body.get('requires_owner_confirmation'):
                    r.update(option_state='owner_confirmation_required',
                             requires_owner_confirmation=body['requires_owner_confirmation'],
                             message=body['message'])
                elif body.get('state') == 'already_matches':
                    r.update(option_state='already_matches', save_dispatched=False)
            problem = native_job_problem(envelope, request)
            if problem:
                r.update(business_ok=False, needs_attention=True, business_problem=problem)
                if (request.get('operation')=='stage' and request.get('parameters',{}).get('stage')=='funding'
                        and str(problem.get('original','')).startswith('afterjslocal(dialog:多项目推荐报错;')):
                    from finance_funding_confirmation import next_action
                    _, paths = self.resolve(case_id)
                    pending = read_json(paths['state'].parent/'pending_write.json') if (paths['state'].parent/'pending_write.json').is_file() else {}
                    authority = read_json(paths['case']).get('material_context',{}).get('budget_warning_confirmation',{})
                    action = next_action(read_json(output['path']),authority,pending,job_id,case_id,request['parameters'].get('tab_id'),read_json(paths['form']))
                    if action:r['next_action']=action
        r.update(job_id=job_id, case_id=case_id, ok=r['status']=='completed', system_result_verified=False)
        attach_job(r, request)
        return masked(r, _registered_paths=registered_paths)

    def command(self, request, folder):
        """唯一命令目录。参数不是shell文本，路径由本案和回执标识解析。"""
        p, claim_paths = self.resolve(request['case_id'])
        op, a, execute = request['operation'], request['parameters'], request['execute']
        if not isinstance(a, dict) or not isinstance(execute, bool): raise APIError('invalid_arguments', '参数须为对象，execute须为布尔值')
        from finance_account import case_account
        account=case_account(self.root,read_json(p),read_json(claim_paths['case']),read_json(claim_paths['form']))
        if account and account.modern:
            frozen_account=request.setdefault('account_userid',account.userid)
            account.bind(frozen_account)
            account.bind(a.get('expected_userid'))
            if isinstance(a.get('plan'),dict):account.bind(a['plan'].get('expected_userid'))
            if op in {'business','read_system','expense_amount','invoice_edit','invoice_retry','invoice_selection','invoice_verification','pdf_export','bill_batch'}:
                a={**a,'expected_userid':account.userid}
                request={**request,'parameters':a}
        from finance_approver_service import assert_can_dispatch
        assert_can_dispatch(self,request)
        from operator_support import claim_hold_blocks
        # 独立释放授权在retry owner解析正式计划后生效，整单暂缓继续拦截其余写入。
        if (execute and not (op == 'invoice_retry' and a.get('action') in ('release', 'confirm'))
                and claim_hold_blocks(request,read_json(claim_paths['case']))):
            raise APIError('claim_on_hold','本案由用户明确整单暂缓；仅允许材料核对、原结果恢复及明确撤销未提交草稿，不能剔除问题费用后继续做单')
        allowed = {'approver_batch':{'action','plan_id','connection_id'},'business': {'action', 'domain', 'tab_id', 'expected_userid', 'source_job_id', 'print_job_id', 'reference_serial', 'staff_query', 'notes_xtype'}, 'print_batch': {'merge_pdf','finance_only','output_root','sequences','plan_fingerprint'}, 'bill_batch': {'action','with_invoices','since','until','serials','limit','scope','refresh','output_root','expected_userid'}, 'material_intake': {'request'}, 'material_ocr': {'action', 'request', 'ocr_job_id'},
                   'pdf_export': {'export_plan','export_root','tab_id','expected_userid','silent','resume_job_id','source_job_id'},
                   'check': {'hashes'}, 'tabs': set(), 'scan': {'paths', 'invoices'}, 'stage': {'stage', 'tab_id','noop_only','warning_job_id','notes_xtype'},
                   'invoice': {'action', 'start', 'count', 'tab_id', 'job_id','repair_baseline_job_id','reuse_source','replace_authority'}, 'read_system': {'mode', 'tab_id', 'job_id', 'artifact_id', 'serial', 'expected_userid'},
                   'record_result': {'kind', 'job_id', 'artifact_id', 'serial', 'outcome', 'note'}, 'activity': {'values', 'check_only', 'allow_incomplete'},
                   'render': {'job_id', 'artifact_id'},
                   'correction': {'action', 'plan', 'group', 'key', 'kind', 'tab_id', 'job_id', 'artifact_id'},
                   'submission': {'action', 'plan', 'tab_id','job_id','artifact_id'},
                   'access': {'action', 'tab_id', 'job_id', 'artifact_id', 'expected_userid', 'silent', 'separate_window','student_id','query','plan','authority','entry','repair','session_only'},
                   'invoice_verification': {'action', 'tab_id', 'invoice_numbers', 'view', 'job_id', 'artifact_id', 'operation_key', 'grid', 'expected_userid'},
                   'invoice_edit': {'action', 'tab_id', 'invoice_number', 'expected_userid', 'job_id', 'artifact_id', 'inspection_job_id', 'inspection_artifact_id'},
                   'expense_amount': {'action', 'group', 'subject', 'expected_userid', 'tab_id', 'source_job_id', 'source_artifact_id', 'job_id', 'artifact_id','claims_path','group_key'},
                   'invoice_sources': {'action', 'invoice_numbers'},
                   'invoice_retry': {'action', 'tab_id', 'expected_userid', 'grid', 'target_guids', 'target_filecodes',
                       'planned_action', 'targets', 'source_job_id', 'source_artifact_id', 'pool_job_id', 'pool_artifact_id',
                       'recognition_job_id', 'recognition_artifact_id', 'inspection_job_id', 'inspection_artifact_id',
                       'plan_job_id', 'plan_artifact_id', 'receipt_job_id', 'receipt_artifact_id', 'job_id', 'artifact_id'},
                   'invoice_selection': {'action', 'tab_id', 'source_job_id', 'source_artifact_id', 'audit_refs',
                       'selectors', 'mode', 'grid', 'serial', 'expected_userid', 'expected_before_guids',
                       'snapshot_job_id', 'snapshot_artifact_id', 'preview_job_id', 'preview_artifact_id', 'job_id', 'artifact_id'}}
        if op not in allowed or set(a)-allowed[op]: raise APIError('unknown_operation', '动作或参数不在固定接口目录')
        if execute and op not in ['approver_batch','stage', 'invoice', 'correction', 'submission', 'access', 'invoice_selection', 'invoice_retry', 'invoice_edit', 'expense_amount', 'pdf_export', 'material_intake', 'material_ocr', 'print_batch', 'bill_batch']: raise APIError('invalid_execute', '只有已支持执行目录允许execute，选票仅apply')
        cmd = [self.python, str(PROJECT/'reimburse.py'), '--bundle', str(p)]
        output = folder/'output.json'
        tab = a.get('tab_id')
        if op == 'read_system' and a.get('mode') == 'open-draft':
            from finance_open_draft import command
            return command(self, request, folder)
        if op == 'read_system' and {'serial', 'expected_userid'} & set(a):
            raise APIError('open_draft_parameters', 'serial/expected_userid仅供固定open-draft入口')
        if op == 'approver_batch':
            from finance_approver_service import command
            return command(self,request,folder)
        if op == 'business':
            from finance_business_api import command
            return command(self, request, folder)
        if op == 'print_batch':
            from finance_print_batch import command
            return command(self, request, folder)
        if op == 'bill_batch':
            from finance_bill_job import command
            return command(self, request, folder)
        if op == 'material_intake':
            from material_intake_service import command
            return command(self, request, folder)
        if op == 'material_ocr':
            from material_ocr_service import command
            return command(self, request, folder)
        if op == 'pdf_export':
            from finance_pdf_export import export_pdf as preview_pdf_export
            _, paths = self.resolve(request['case_id'])
            form = read_json(paths['form'])
            case = {'case_id':request['case_id'],'serial':form.get('serial')}
            if form.get('expected_userid'):case['expected_userid']=form['expected_userid']
            if a.get('source_job_id') is not None:
                from finance_reference_export import reference_export_case
                case = reference_export_case(self, request)
            elif a.get('export_plan',{}).get('view_kind')in {'formal_print_api','details'}:
                case.update(amount=form['amount'],basic={'fields':{'t-abst':form['basic']['fields']['t-abst']}})
            root = a.get('export_root')
            if not isinstance(root, str) or not Path(root).is_absolute() or not any(Path(root).resolve().is_relative_to(x) for x in self.material_roots):
                raise APIError('material_root', 'PDF导出根须是material-root内的明确绝对路径')
            pdf_preview=preview_pdf_export(case, a.get('export_plan'), root, folder/'pdf_export', tab, a.get('expected_userid'), a.get('silent',True), False)
            atomic_json(folder/'pdf_case.json', case)
            atomic_json(folder/'pdf_plan.json', a['export_plan'])
            command = [self.python,str(PROJECT/'tools/finance_pdf_export.py'),'--case',str(folder/'pdf_case.json'),
                       '--plan',str(folder/'pdf_plan.json'),'--export-root',root,'--output-directory',str(folder/'pdf_export'),
                       '--tab-id',tab,'--expected-userid',a['expected_userid']]
            if a.get('resume_job_id'):
                from finance_pdf_export import print_recovery, digest, encoded
                old=self.job_folder(request['case_id'],a['resume_job_id'])
                prior=read_json(old/'request.json');status=self.result(request['case_id'],a['resume_job_id'])
                if prior.get('operation')!='pdf_export' or status.get('status') not in ('failed','unknown') or any(prior['parameters'].get(k)!=a.get(k) for k in ['export_plan','export_root','tab_id','expected_userid','silent','source_job_id']):
                    raise APIError('print_recovery_binding','只能恢复同案、原计划及原工作页的失败导出')
                self.pdf_export_inspect(request['case_id'],a['resume_job_id'])
                binding={'case_id':request['case_id'],'serial':case['serial'],'tab_id':tab,
                    'expected_userid':a['expected_userid'],'plan_sha256':digest(encoded(a['export_plan'])),'destination':pdf_preview['destination']}
                recovery=print_recovery(old/'pdf_export',binding)
                if recovery.get('kind')=='not_dispatched':raise APIError('print_not_dispatched','原动作已确定未派发，不属于下载恢复；先结束原阻挡任务，再用新打印意图')
                atomic_json(folder/'pdf_recovery.json',recovery)
                command+=['--recovery',str(folder/'pdf_recovery.json')]
            return command+(['--no-silent'] if a.get('silent',True) is False else [])+(['--execute'] if execute else [])
        if op in ['stage', 'invoice', 'correction', 'read_system'] and (execute or op == 'read_system'):
            if not isinstance(tab, str) or not re.fullmatch(r'\d+', tab): raise APIError('tab_id_required', '现场操作必须传tabs查到的当前财务tab_id')
        if op == 'access':
            if tab is not None and (not isinstance(tab, str) or not re.fullmatch(r'\d+', tab)):
                raise APIError('invalid_tab_id', 'tab_id须为当前数字ID')
            action = a.get('action') or ('ensure' if execute else 'check')
            if action in {'sessions','portal'}:
                from finance_session_tidy import target_account
                userid = a.get('expected_userid')
                allowed = {'action','expected_userid'} | ({'tab_id','entry','silent'} if action=='portal' else set())
                if set(a)-allowed or action=='portal' and (not tab or a.get('silent',True) is not True):
                    raise APIError('finance_session_arguments','须明确本案及固定参数，门户入口须给标签并使用静默模式')
                command = [self.python,str(PROJECT/'tools/finance_account.py'),action,'--workspace',str(self.root),
                           '--case-id',request['case_id'],'--output',str(output)]
                if action=='portal' or execute or userid is not None:
                    target_account(self,request['case_id'],userid)
                if userid is not None:
                    command += ['--expected-userid',userid]
                if action=='sessions':
                    return command+(['--tidy','--request-id',request['request_id']] if execute else [])
                from finance_page_contracts import portal_contract
                portal_contract(a.get('entry'))
                return command+['--tab-id',tab,'--entry',a['entry'],
                                '--request-id',request['request_id']]+(['--execute'] if execute else [])
            if action in {'legacy-overseas-prepare', 'legacy-overseas-create',
                          'legacy-overseas-recover', 'legacy-overseas-payees', 'legacy-overseas-settlement-prepare'}:
                from finance_legacy_overseas_create import command as legacy_overseas_command
                return legacy_overseas_command(self, request, folder)
            if action in {'remuneration-inspect','remuneration-lookup-person','remuneration-add-person','remuneration-create-claim','remuneration-save','remuneration-readback','remuneration-recover'}:
                from finance_native_remuneration import command as remuneration_command
                return remuneration_command(self,request,folder)
            if action in {'remuneration-funding-other-open','remuneration-funding-other-select','remuneration-funding-other-add'}:
                if not execute or set(a)!={'action','tab_id','expected_userid'}:raise APIError('funding_query_scope','须明确本案、账号及标签')
                form=self.resolve(request['case_id'])[1]['form']
                if read_json(form).get('system_mode')!='remuneration':raise APIError('funding_query_scope','须已绑定薪酬单')
                return [self.python,str(PROJECT/'tools/finance_cli.py'),{'remuneration-funding-other-open':'funding-other-open','remuneration-funding-other-select':'funding-other-select','remuneration-funding-other-add':'funding-other-add'}[action],'--case',str(form),'--output',str(output),'--tab-id',tab]
            if action=='remuneration-payment-close':
                if not execute or set(a)!={'action','tab_id','expected_userid'}:raise APIError('remuneration_scope','返回须本案账号及标签')
                return [self.python,str(PROJECT/'tools/finance_cli.py'),'close-payments','--case',str(self.resolve(request['case_id'])[1]['form']),'--output',str(output),'--tab-id',tab,'--expected-userid',a['expected_userid']]
            if action=='remuneration-payment-inspect':
                if execute or set(a)!={'action','tab_id','expected_userid'}:raise APIError('remuneration_scope','薪酬结算检查只读，须本案账号及标签')
                return [self.python,str(PROJECT/'tools/finance_cli.py'),'remuneration-payment-inspect','--case',str(self.resolve(request['case_id'])[1]['form']),'--output',str(output),'--tab-id',tab]
            if action=='remuneration-funding-search':
                if not execute or set(a)!={'action','tab_id','expected_userid','query'}or not isinstance(a['query'],str)or not 1<=len(a['query'])<=40:raise APIError('funding_query_scope','须明确查询词、账号及标签')
                form=self.resolve(request['case_id'])[1]['form']
                if read_json(form).get('system_mode')!='remuneration':raise APIError('funding_query_scope','须已绑定薪酬单')
                return [self.python,str(PROJECT/'tools/finance_cli.py'),'funding-query','--case',str(form),'--output',str(output),'--tab-id',tab,'--group',a['query']]
            if action in {'remuneration-basic-open','remuneration-teacher-lookup','remuneration-funding-open','remuneration-payments-open','remuneration-expenses-open'}:
                if not execute or set(a)!={'action','tab_id','expected_userid'}:raise APIError('remuneration_section_scope','薪酬栏目须本案、账号及标签')
                form=self.resolve(request['case_id'])[1]['form']
                if read_json(form).get('system_mode')!='remuneration':raise APIError('remuneration_section_scope','须已绑定薪酬单')
                return [self.python,str(PROJECT/'tools/finance_cli.py'),'teacher-lookup'if action=='remuneration-teacher-lookup'else'navigate','--case',str(form),'--output',str(output),'--tab-id',tab]+([]if action=='remuneration-teacher-lookup'else['--section',{'remuneration-basic-open':'basic','remuneration-funding-open':'funding','remuneration-payments-open':'payments','remuneration-expenses-open':'expenses'}[action]])
            if action=='remuneration-create-claim':
                if not execute or set(a)!={'action','tab_id','expected_userid','job_id','artifact_id'}:raise APIError('remuneration_create_scope','薪酬建单须冻结本项完整人员清单')
                source=self.artifact(request['case_id'],a['job_id'],a['artifact_id'])
                return [self.python,str(PROJECT/'tools/finance_remuneration_entry.py'),'--case',str(self.resolve(request['case_id'])[1]['case']),'--tab-id',tab,'--expected-userid',a['expected_userid'],'--output',str(output),'--action','create-claim','--source',str(source)]
            if action=='remuneration-add-person':
                if not execute or set(a)!={'action','tab_id','expected_userid','student_id','job_id','artifact_id'}:raise APIError('remuneration_add_scope','薪酬添加须冻结人员查询来源')
                source=self.artifact(request['case_id'],a['job_id'],a['artifact_id'])
                return [self.python,str(PROJECT/'tools/finance_remuneration_entry.py'),'--case',str(self.resolve(request['case_id'])[1]['case']),'--tab-id',tab,'--expected-userid',a['expected_userid'],'--output',str(output),'--action','add-person','--student-id',a['student_id'],'--source',str(source)]
            if action in {'remuneration-entry','remuneration-student-category','remuneration-inspect','remuneration-activity-setup','remuneration-open-person','remuneration-lookup-person','remuneration-clear-length-rejection','remuneration-confirm-added','remuneration-close-person','remuneration-confirm-create'}:
                if execute!=(action!='remuneration-inspect') or set(a)-({'action','tab_id','expected_userid','student_id'} if action in {'remuneration-lookup-person','remuneration-clear-length-rejection','remuneration-confirm-added'} else {'action','tab_id','expected_userid'}) or not tab or not re.fullmatch(r'[A-Za-z0-9]{2,40}',a.get('expected_userid')or''):
                    raise APIError('remuneration_entry_scope','打开薪酬入口须本案、账号、原生标签及execute=true')
                return [self.python,str(PROJECT/'tools/finance_remuneration_entry.py'),'--case',str(self.resolve(request['case_id'])[1]['case']),'--tab-id',tab,'--expected-userid',a['expected_userid'],'--output',str(output),'--action',{'remuneration-entry':'open','remuneration-student-category':'student-category','remuneration-inspect':'inspect','remuneration-activity-setup':'activity-setup','remuneration-open-person':'open-person','remuneration-lookup-person':'lookup-person','remuneration-clear-length-rejection':'clear-length-rejection','remuneration-confirm-added':'confirm-added','remuneration-close-person':'close-person','remuneration-confirm-create':'confirm-create'}[action]]+(['--student-id',str(a['student_id'])]if 'student_id'in a else[])
            if action=='applicant-verification-open':
                from finance_applicant_verification import command as verification_command
                return verification_command(self,request,folder)
            if action=='restore-context':
                if not execute or set(a)-{'action'}:
                    raise APIError('execution_mode_restore','恢复本案上下文须execute=true，不接受其他目标')
                return [self.python,str(PROJECT/'tools/finance_execution_mode.py'),'--case',str(self.resolve(request['case_id'])[1]['case']),'--root',str(self.root),'--output',str(output)]
            if action=='diagnose':
                if execute or not isinstance(tab,str) or set(a)-{'action','tab_id'}:
                    raise APIError('finance_session_arguments','diagnose仅对明确tab_id只读诊断，不登录或导航')
                return [self.python,str(PROJECT/'tools/finance_access.py'),'diagnose','--tab-id',tab,'--request-id',request['request_id'],'--output',str(output)]
            if action in {'inspect-legacy', 'check-legacy', 'inspect-legacy-overseas',
                          'legacy-order-lookup', 'legacy-funding-lookup'}:
                userid = a.get('expected_userid')
                keys = {'action', 'tab_id', 'expected_userid'}
                query_arg = []
                if action.endswith('-lookup'):
                    from finance_access import valid_legacy_lookup_query
                    query = a.get('query')
                    if not valid_legacy_lookup_query(action, query):
                        raise APIError('finance_session_arguments', '查询须给出有效经费编号、单号或明确摘要片段')
                    keys.add('query')
                    query_arg = ['--query=' + query]
                if (execute != (action == 'inspect-legacy') or not isinstance(tab, str) or not isinstance(userid, str)
                        or not re.fullmatch(r'[A-Za-z0-9]{2,40}', userid)
                        or set(a) != keys):
                    raise APIError('finance_session_arguments', '旧报账入口和会话检查须指定本案工作页及账号')
                return [self.python, str(PROJECT/'tools/finance_access.py'), action, '--tab-id', tab,
                        '--expected-userid', userid, '--request-id', request['request_id'], '--output', str(output), *query_arg]
            if action == 'open-legacy':
                if not execute or not isinstance(tab, str) or set(a) != {'action', 'tab_id', 'job_id', 'artifact_id'}:
                    raise APIError('finance_session_arguments', '旧报账开页须引用同案同标签的门户检查回执')
                source, inspection, prior = self._typed_case_artifact(
                    request['case_id'], a['job_id'], a['artifact_id'], 'access', ['inspect-legacy'])
                if (prior.get('parameters', {}).get('tab_id') != tab or inspection.get('tab_id') != tab
                        or inspection.get('request_id') != prior.get('request_id')):
                    raise APIError('finance_session_arguments', '门户检查回执与本次标签不一致')
                return [self.python, str(PROJECT/'tools/finance_access.py'), action, '--tab-id', tab,
                        '--inspection', str(source), '--request-id', request['request_id'], '--output', str(output)]
            if action in {'check-page','check-backend'}:
                if execute or not isinstance(tab, str) or not re.fullmatch(r'[0-9]+', tab) or set(a)-{'action','tab_id','expected_userid'} or not isinstance(a.get('expected_userid'), str) or not re.fullmatch(r'[A-Za-z0-9]{2,40}', a['expected_userid']):
                    raise APIError('finance_session_arguments', action+'仅静默只读，须明确tab_id和expected_userid，不接URL或脚本')
                if action == 'check-backend':
                    return [self.python,str(PROJECT/'tools/finance_backend_health.py'),'--case-id',request['case_id'],
                            '--tab-id',tab,'--expected-userid',a['expected_userid'],'--output',str(output)]
                return [self.python, str(PROJECT/'tools/finance_session.py'), 'check-page', '--case-id', request['case_id'], '--tab-id', tab, '--expected-userid', a['expected_userid'], '--output', str(output)]
            if action == 'fresh-session':
                # 学校按会话“当前单据”挂接薪酬添加；退出重登取得空会话。全部案件无待核写入、无其他运行任务才退出。
                if not execute or not isinstance(tab, str) or set(a)-{'action','tab_id'}:
                    raise APIError('finance_session_arguments', 'fresh-session须execute=true并给当前智能报销tab_id')
                busy = [p.parent.name for p in (self.root/'cases').glob('*/pending_write.json')]
                busy += [c.name for c in self.jobs.glob('*') if c.is_dir() and c.name != request['case_id'] and self.active_jobs(c.name)]
                if busy: raise APIError('case_busy', '以下案件有待核写入或运行中任务，先处理再退出会话：'+'、'.join(sorted(set(busy))))
                return [self.python, str(PROJECT/'tools/finance_access.py'), 'fresh-session', '--tab-id', tab,
                        '--case-id', request['case_id'], '--request-id', request['request_id'], '--output', str(output)]
            if action == 'resume-login':
                from finance_login_resume import command as resume_login_command
                return resume_login_command(self,request,a,output)
            if action in ['new-interface', 'recover-interface','wake-interface']:
                cmd = [self.python, str(PROJECT/'tools/finance_session.py'), action,
                       '--case-id', request['case_id'], '--output', str(output)]
                if action in ['new-interface','wake-interface']:
                    if not execute or (action=='wake-interface' and tab is None) or set(a)-({'action','tab_id','silent','separate_window'} if action=='new-interface' else {'action','tab_id'}):
                        raise APIError('finance_session_arguments', '开页须execute=true；唤醒须旧tab_id；不接URL/脚本/其他路径')
                    if 'silent' in a and type(a['silent']) is not bool: raise APIError('finance_session_arguments','silent须为布尔开关')
                    if 'separate_window' in a and type(a['separate_window']) is not bool:raise APIError('finance_session_arguments','separate_window须为布尔开关')
                    from finance_execution_mode import validate_mode
                    mode=validate_mode(read_json(self.resolve(request['case_id'])[1]['case']).get('material_context',{}).get('execution_mode'),request['case_id'])
                    silent=a.get('silent',mode['mode']!='full_control')
                    return cmd+['--request-id', request['request_id']]+(['--tab-id', tab] if tab is not None else [])+(['--allow-foreground-open'] if action=='new-interface' and silent is False else [])+(['--separate-window']if a.get('separate_window')else[])
                if execute or set(a)-{'action', 'job_id', 'artifact_id'}:
                    raise APIError('finance_session_arguments', '恢复只引用同案job/artifact，execute=false，不新开界面')
                source = self.artifact(request['case_id'], a.get('job_id'), a.get('artifact_id'))
                previous = read_json(self.job_folder(request['case_id'], a.get('job_id'))/'request.json')
                native = read_json(source)
                if previous.get('operation') != 'access' or previous.get('parameters', {}).get('action') != 'new-interface' or native.get('schema') not in ['ustc-finance-session-v1','ustc-finance-background-plan-v1','ustc-finance-page-open-v2'] or native.get('case_id') != request['case_id'] or native.get('request_id') != previous.get('request_id') or native.get('old_tab_id') != previous.get('parameters', {}).get('tab_id'):
                    raise APIError('finance_session_source', '只能盘点同案正式新界面原意图/SHA回执，不重发启动')
                return cmd+['--request-id', previous['request_id'], '--receipt', str(source)]+(['--tab-id', native['old_tab_id']] if native['old_tab_id'] is not None else [])+(['--allow-foreground-open'] if native.get('silent',True) is False else [])+(['--separate-window']if native.get('separate_window')else[])
            if action not in ['check', 'ensure'] or (action == 'ensure') != execute or set(a)-{'action', 'tab_id', 'session_only'}:
                raise APIError('finance_session_arguments', 'access仅check/ensure/new-interface/recover-interface；动作与execute须一致')
            if 'session_only' in a and (action != 'ensure' or type(a['session_only']) is not bool):
                raise APIError('finance_session_arguments', 'session_only仅用于ensure，且须为布尔值')
            cmd = [self.python, str(PROJECT/'tools/finance_access.py'), 'ensure' if execute else 'check']
            if execute:
                cmd += ['--request-id', request['request_id'], '--output', str(output)]
                if a.get('session_only') is True:
                    cmd += ['--session-only']
                elif sys.platform == 'win32' or mac_native_enabled():
                    cmd += ['--case-id', request['case_id'], '--allow-credential-login']
                if tab is not None: cmd += ['--keep-internal-tab']
        elif op == 'invoice_verification':
            cmd = self._invoice_verification_command(request['case_id'], a, folder, output)
        elif op == 'invoice_sources':
            cmd = self._invoice_sources_command(request['case_id'], a, output)
        elif op == 'invoice_retry':
            return self._invoice_retry_command(request['case_id'], a, folder, output, execute, request['request_id'])
        elif op == 'invoice_edit':
            return self._invoice_edit_command(request['case_id'], a, folder, output, execute, request['request_id'])
        elif op == 'expense_amount':
            return self._expense_amount_command(request['case_id'], a, folder, output, execute, request['request_id'])
        elif op == 'invoice_selection':
            cmd = self._invoice_selection_command(request['case_id'], a, folder, output, execute, request['request_id'])
        elif op == 'check': cmd += ['check', '--output', str(output)]+(['--hashes'] if a.get('hashes', True) else [])
        elif op == 'tabs': cmd += ['tabs']
        elif op == 'scan':
            if not isinstance(a.get('paths'), list) or not a['paths']: raise APIError('invalid_paths', '给出材料绝对路径列表')
            cmd += ['scan', *map(str, [self.material_path(x) for x in a['paths']]), '--output', str(output)]+(['--invoices'] if a.get('invoices', True) else [])
        elif op == 'stage':
            from finance_options import STAGE as OPTIONS_STAGE
            if a.get('stage') == OPTIONS_STAGE:
                from finance_native_submission import stage_command
                if a.get('warning_job_id'):
                    raise APIError('invalid_arguments', '选项阶段不续办经费提示')
                return stage_command(self, request, folder)
            if a.get('warning_job_id'):
                from finance_funding_confirmation import command
                return command(self,request,folder)
            if a.get('stage') not in STAGES: raise APIError('unsupported_stage', 'stage须为已支持阶段')
            from finance_native_stage import STAGES as HTTP_STAGES, command as http_stage_command
            if a['stage'] in HTTP_STAGES:
                return http_stage_command(self, request, folder)
            from reimburse import guard_step
            _, paths = self.resolve(request['case_id'])
            guard_step(read_json(paths['form']), a['stage'])
            cmd += ['step', a['stage']]+(['--execute'] if execute else [])
        elif op == 'invoice':
            action = a.get('action')
            if a.get('repair_baseline_job_id')is not None and action!='attachments-save':raise APIError('invalid_arguments','空附件基线仅用于本案附件关联修复保存')
            if a.get('reuse_source')is not None and action not in {'attachments-save','attachments-resume'}:raise APIError('invalid_arguments','原案附件复用仅用于明确撤单重做的保存或接续')
            if a.get('replace_authority')is not None and action!='attachments-save':raise APIError('invalid_arguments','换附件授权仅用于补充附件保存')
            if action in {'attachments-save','attachments-readback','attachments-recover','attachments-resume'}:
                from finance_note_files import command as note_files_command
                return note_files_command(self,request,folder)
            if action in {'domestic-allowance-inspect','domestic-allowance-finalize','domestic-travel-add-prepare','domestic-travel-add-save','domestic-travel-add-recover','domestic-allowance-edit-prepare','domestic-allowance-edit-save','domestic-allowance-edit-recover'}:
                from finance_domestic_allowance import command as domestic_allowance_command
                return domestic_allowance_command(self,request,folder)
            if action in {'draft-cancel-prepare','draft-cancel','draft-cancel-recover'}:
                from finance_claim_cancel import command as cancel_command
                return cancel_command(self,request,folder)
            if action=='upload-release':
                from finance_upload_release import command as release_command
                return release_command(self,request,folder)
            if action in {'allowance-create','allowance-readback','allowance-recover'}:
                from finance_allowance import command
                return command(self,request,folder)
            if action in {'nonvat-inspect','allowance-inspect','allowance-prepare','nonvat-save','nonvat-readback','nonvat-recover','nonvat-select'}:
                from finance_supplement import command as supplement_command
                return supplement_command(self,request,folder)
            if action in {'upload-recognize','upload-recognize-resume','upload-recover-recognition'}:
                from finance_upload_recognition import command as recognition_command
                return recognition_command(self, request, folder)
            if action in {'create-draft','resume-draft'}:
                from finance_native_create import command as create_command
                return create_command(self,request,folder)
            if action in {'upload','upload-resume'}:
                if action=='upload':
                    start,count=a.get('start',0),a.get('count',10)
                    if type(start)is not int or type(count)is not int or start<0 or not 1<=count<=10:raise APIError('batch_size','start为非负整数，count为1至10')
                    _,paths=self.resolve(request['case_id'])
                    for row in read_json(paths['invoices']).get('original_files',[])[start:start+count]:
                        visual=row.get('visual_check');verified=visual in ['verified','user_confirmed']if isinstance(visual,str)else isinstance(visual,dict)and visual.get('status')=='verified'
                        if row.get('ocr_issues') and not verified:raise APIError('invoice_needs_review','本批原件有OCR异常；先查看原件并verify_invoice登记核对')
                from finance_native_upload import command as upload_command
                return upload_command(self,request,folder)
            if a.get('job_id')is not None:raise APIError('invoice_job_reference','job_id只用于原HTTP上传恢复')
            if action in ['open-pool', 'open-upload', 'read', 'save-upload', 'create-draft','resume-draft']: cmd += ['invoice', action]
            else: raise APIError('unsupported_invoice_action', '未知发票动作；无删除接口')
            if execute: cmd += ['--execute']
        elif op == 'correction':
            from finance_returned import ACTIONS as RETURNED_ACTIONS
            if a.get('action') in RETURNED_ACTIONS:
                from finance_returned import command as returned_command
                return returned_command(self,request,folder)
            from correction import validate_plan
            action = a.get('action')
            if isinstance(a.get('plan'),dict)and a['plan'].get('native_keys')and action in {'inspect','apply','verify','recover'}:
                for row in a['plan'].get('people',[]):
                    source=self.material_path(row['source_file'])
                    if source.suffix.lower()not in ['.pdf','.ofd','.png','.jpg','.jpeg']:raise APIError('correction_source','逐票方案只接受原始票据文件')
                from finance_native_split import command as split_command
                return split_command(self,request,folder)
            if action not in ['check', 'verify', 'apply', 'begin', 'open', 'select', 'update', 'save', 'return', 'remark', 'basic', 'basic-read', 'basic-close', 'drafts', 'resume']:
                raise APIError('unsupported_correction', '只提供逐票拆分动作，不提供审批同意或重建')
            if not isinstance(a.get('plan'), dict): raise APIError('correction_plan', 'plan须含票据、人员、往返用途及经费上限')
            for row in a['plan'].get('people', []):
                source = self.material_path(row['source_file'])
                if source.suffix.lower() not in ['.pdf', '.ofd', '.png', '.jpg', '.jpeg']:
                    raise APIError('correction_source', '逐票方案只接受原始票据文件')
            _, paths = self.resolve(request['case_id'])
            validate_plan(a['plan'], read_json(paths['form']))
            if action == 'basic':
                from correction import basic_fields
                basic_fields(a['plan'])
            proposal = folder/'correction_input.json'; atomic_json(proposal, a['plan'])
            cmd += ['correction', action, '--input', str(proposal), '--output', str(output)]
            for flag in ['group', 'key', 'kind']:
                if a.get(flag): cmd += ['--'+flag, a[flag]]
            if action == 'verify': cmd += ['--readback', str(self.artifact(request['case_id'], a.get('job_id'), a.get('artifact_id')))]
            if execute: cmd += ['--execute']
        elif op == 'submission':
            if a.get('action')in {'applicant-inspect','applicant-agree','applicant-reject','applicant-readback','applicant-recover','applicant-refresh','applicant-documents'}:
                from finance_native_applicant import command as applicant_command
                return applicant_command(self,request,folder)
            if a.get('action')in {'workflow-inspect','next','promise','department','applicant-prepare','workflow-readback','workflow-recover'}:
                from finance_native_workflow import command as workflow_command
                return workflow_command(self,request,folder)
            if a.get('action')in {'options','inspect','options-recover'}:
                from finance_native_submission import command as submission_command
                return submission_command(self,request,folder)
            from submission import ACTIONS, validate_plan
            action = a.get('action')
            if action not in ACTIONS: raise APIError('unsupported_submission', '提交动作须为inspect/delivery-open/options/next/promise/department/applicant-agree/applicant-reject')
            if not isinstance(a.get('plan'), dict): raise APIError('submission_plan', 'plan须包含本案单号、摘要、电话、无合同、打印选项及用户授权')
            _, paths = self.resolve(request['case_id'])
            form = read_json(paths['form'])
            validate_plan(a['plan'], form)
            if execute and (not isinstance(tab, str) or not re.fullmatch(r'\d+', tab)):
                raise APIError('tab_id_required', '提交现场操作必须传当前财务tab_id')
            proposal = folder/'submission_input.json'; atomic_json(proposal, a['plan'])
            cmd += ['submit', action, '--input', str(proposal), '--output', str(output)]
            if execute: cmd += ['--execute']
        elif op == 'read_system':
            mode = a.get('mode', 'readback')
            if mode in ['status', 'readback']:
                _, paths = self.resolve(request['case_id'])
                if read_json(paths['form']).get('serial'): cmd += [mode, '--output', str(output)]
                else: cmd += ['invoice', 'read', '--execute']  # 建单前也能独立读上传追踪和原生票据池。
            elif mode == 'recover':
                source=self.artifact(request['case_id'],a.get('job_id'),a.get('artifact_id'));original_folder=self.job_folder(request['case_id'],a.get('job_id'));native_input=original_folder/'native-stage-input.json'
                options_input = original_folder/'native-submission-input.json'
                if options_input.is_file() and 'effective_options' in read_json(options_input):
                    original = read_json(original_folder/'request.json')
                    if (original.get('operation') != 'stage' or original['parameters'].get('stage') != 'options'
                            or original.get('execute') is not True or source != original_folder/'output.json'):
                        raise APIError('native_options_recover','只恢复同案原选项阶段output marker')
                    return [self.python, str(PROJECT/'tools/finance_native_submission.py'),
                            '--input', str(options_input), '--output', str(output), '--recover']
                if native_input.is_file():
                    original=read_json(original_folder/'request.json')
                    if original.get('operation')!='stage'or original.get('execute')is not True or source!=original_folder/'output.json':raise APIError('native_stage_recover','只恢复同案原HTTP阶段output marker')
                    return[self.python,str(PROJECT/'tools/finance_native_stage.py'),'--input',str(native_input),'--output',str(output),'--recover']
                cmd += ['recover','--receipt',str(source)]
            else: raise APIError('unsupported_read', 'mode为status/readback/recover/open-draft')
        elif op == 'record_result':
            source = self.artifact(request['case_id'], a.get('job_id'), a.get('artifact_id'))
            kind = a.get('kind')
            if kind == 'register-originals':
                original_request = read_json(self.job_folder(request['case_id'], a['job_id'])/'request.json')
                if original_request.get('operation') == 'invoice_sources':
                    path, manifest, original_request = self._typed_case_artifact(request['case_id'],a['job_id'],a['artifact_id'],'invoice_sources',['manifest'])
                    if self.result(request['case_id'],a['job_id']).get('status') != 'completed':
                        raise APIError('invoice_registration_source','原票源任务尚未完成')
                    from case_invoice_sources import registration_input
                    converted = registration_input(manifest,read_json(claim_paths['case']),self.material_roots)
                    converted['source_reference'] = {'job_id':a['job_id'],'artifact_id':a['artifact_id'],
                        'sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
                    source = folder/'verified_source_registration.json'
                    if source.exists() and read_json(source) != converted:
                        raise APIError('invoice_registration_changed','原登记输入已变，只核对原任务，不覆盖')
                    if not source.exists():atomic_json(source,converted)
            flags = {'register-originals': '--scan-result', 'select-invoices': '--pool-receipt', 'bind-serial': '--receipt', 'ack-write': '--readback'}
            if kind not in flags: raise APIError('unsupported_record', '未知回执登记动作')
            cmd += [kind, flags[kind], str(source)]
            if kind == 'bind-serial':
                if not re.fullmatch(r'\d+', a.get('serial') or ''): raise APIError('invalid_serial', 'serial须为实际系统数字单号')
                cmd += ['--serial', a['serial']]
            if kind == 'ack-write':
                if a.get('outcome') not in ['saved', 'staged', 'not_applied', 'needs_correction'] or not a.get('note', '').strip():
                    raise APIError('readback_note', 'outcome和按清单核对的note必填；不以请求发出作为saved')
                cmd += ['--outcome', a['outcome'], '--note', a['note']]
        elif op == 'activity':
            if not isinstance(a.get('values'), dict): raise APIError('invalid_activity', 'values须为模板输入对象')
            if not isinstance(a.get('allow_incomplete',False),bool) or not isinstance(a.get('check_only',True),bool):raise APIError('invalid_activity','allow_incomplete/check_only须为布尔值')
            atomic_json(folder/'activity_input.json', a['values'])
            cmd += ['activity', '--input', str(folder/'activity_input.json')]
            if a.get('allow_incomplete',False):cmd += ['--allow-incomplete']
            if a.get('check_only', True): cmd += ['--check-only']
            else: cmd += ['--output', str(folder/'activity.docx')]
        elif op == 'render':
            source = self.artifact(request['case_id'], a.get('job_id'), a.get('artifact_id'))
            if source.suffix != '.docx': raise APIError('render_source', 'render选activity任务中的DOCX产物')
            cmd += ['render', '--input', str(source), '--directory', str(folder/'render')]
        if tab and op != 'invoice_selection': cmd += ['--tab-id', tab]
        return cmd
