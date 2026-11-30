"""发票和金额类操作的命令组装：校验任务参数、冻结脚本、产出受控命令。

从assistant_api按职责拆出，AssistantService经混入使用，行为和参数合同不变。
"""
import hashlib
import json
import os
from pathlib import Path
import re

from assistant_contract import APIError
from assistant_files import atomic_json, read_json

PROJECT = Path(__file__).resolve().parents[1]


class InvoiceCommandMixin:
    def _expense_amount_command(self, case_id, params, folder, output, execute, request_id):
        action=params.get('action')
        # 新HTTP金额任务只领用同案正式artifact；旧未知任务的恢复仍保留原入口。
        source_job=params.get('source_job_id')or params.get('job_id')
        native_source=bool(source_job and(self.job_folder(case_id,source_job)/'native-amount-input.json').is_file())
        if action=='inspect'and not source_job or native_source:
            from finance_native_amount import command as native_command
            try:return native_command(self,{'case_id':case_id,'parameters':params,'execute':execute,'request_id':request_id},folder)
            except (ValueError,KeyError,TypeError,OSError)as error:raise APIError('expense_amount_source',str(error))from error
        if params.get('group_key') is not None:
            raise APIError('expense_amount_source','报销分组编号仅支持已登记的原生金额接口')
        from finance_expense_amount import base_request, bind_source, validate_source, open_script, return_script, same_target,prepare_reduction,save_script
        action = params.get('action')
        if action not in ['open', 'inspect', 'return', 'recover','save'] or execute and action not in ['open', 'return','save']:
            raise APIError('expense_amount_action', '仅支持窗口open/inspect/return/recover及有完整逐票准备的save')
        if action!='save' and params.get('claims_path')is not None:raise APIError('expense_amount_action','claims_path仅用于save')
        _, paths = self.resolve(case_id)
        form = read_json(paths['form'])
        try: request = base_request(form, params.get('group'), params.get('subject'), params.get('expected_userid'), params.get('tab_id'))
        except ValueError as error: raise APIError('expense_amount_identity', str(error)) from error
        extra = []
        if action in ['open', 'return','save']:
            if params.get('job_id') is not None or params.get('artifact_id') is not None:
                raise APIError('expense_amount_source', 'open/return仅接受source_job_id/source_artifact_id独立检查')
            source, data, previous = self._typed_case_artifact(case_id, params.get('source_job_id'), params.get('source_artifact_id'), 'expense_amount', ['inspect'])
            if previous['parameters'].get('tab_id') != request['tab_id']:
                raise APIError('expense_amount_source', '来源必须为本标签独立检查')
            try:
                if action == 'open':
                    if form.get('review', {}).get('workflow_started'): raise ValueError('已有流程，不能打开草稿金额修改窗口')
                    provenance = {'path': str(source), 'sha256': hashlib.sha256(source.read_bytes()).hexdigest(), 'job_id': params['source_job_id'], 'artifact_id': params['source_artifact_id']}
                    request = bind_source(request, data, provenance)
                    open_script(request, request_id)
                elif action=='return':
                    frozen = read_json(self.job_folder(case_id, params['source_job_id'])/'expense_amount_request.json')
                    if not same_target(request, data.get('result', data)): raise ValueError('返回检查的案件/账号/单号/分组不符')
                    request = validate_source(frozen)
                    return_script(request, data, request_id)
                    extra = ['--readback', str(source)]
                else:
                    frozen=read_json(self.job_folder(case_id,params['source_job_id'])/'expense_amount_request.json')
                    if not same_target(request,data.get('result',data)):raise ValueError('减报来源目标不同')
                    request=validate_source(frozen)
                    claims_file=Path(str(params.get('claims_path','')))
                    if (not claims_file.is_absolute()or not claims_file.is_file()or claims_file.suffix.lower()!='.json'
                        or not any(claims_file.resolve().is_relative_to(root)for root in self.material_roots)
                        or claims_file.stat().st_size>1024*1024):
                        raise ValueError('逐票申请清单须为授权材料根内的明确JSON文件')
                    claims=read_json(claims_file)
                    preparation=prepare_reduction(request,data,{'path':str(source),'sha256':hashlib.sha256(source.read_bytes()).hexdigest(),'job_id':params['source_job_id'],'artifact_id':params['source_artifact_id']},claims)
                    save_script(request,preparation,request_id)
                    prepared_path=folder/'expense_amount_reduction.json';atomic_json(prepared_path,preparation)
                    extra=['--preparation',str(prepared_path)]
            except (ValueError, TypeError, KeyError, OSError) as error:
                raise APIError('expense_amount_source', str(error)) from error
        else:
            if params.get('source_job_id') is not None or params.get('source_artifact_id') is not None:
                raise APIError('expense_amount_source', '检查/恢复只接受原open/return的job_id/artifact_id')
            if action == 'recover' or params.get('job_id') is not None or params.get('artifact_id') is not None:
                source, data, previous = self._typed_case_artifact(case_id, params.get('job_id'), params.get('artifact_id'), 'expense_amount', ['open', 'return'])
                original = read_json(self.job_folder(case_id, params['job_id'])/'expense_amount_request.json')
                if any(original.get(k) != request.get(k) for k in ['case_id', 'serial', 'group', 'subject', 'expected_userid', 'tab_id']):
                    raise APIError('expense_amount_source', '须引用同案同号同组同标签的原窗口意图')
                try: request = validate_source(original)
                except (ValueError, OSError) as error: raise APIError('expense_amount_source', str(error)) from error
                if action == 'recover':
                    marker = data.get('result_marker')
                    if data.get('tab_id') != request['tab_id'] or not re.fullmatch(r'reimbursement-result-[a-f0-9]{32}', str(marker)):
                        raise APIError('expense_amount_recovery', '原任务须保留同标签的原生marker；不重放')
                    extra = ['--original-marker', marker]
        request_path = folder/'expense_amount_request.json'
        atomic_json(request_path, request)
        bundle_path, _ = self.resolve(case_id)
        return [self.python, str(PROJECT/'reimburse.py'), '--bundle', str(bundle_path), 'expense-amount', action,
                '--input', str(request_path), '--request-id', request_id, '--output', str(output), *extra] + (['--execute'] if execute else [])

    def _invoice_edit_command(self, case_id, params, folder, output, execute, request_id):
        from finance_invoice_edit import validate, SCHEMA, MEDICAL_SCHEMA
        action = params.get('action')
        if action not in ['run','open','medical-run','medical-open','medical-save','medical-close','medical-return','journey','airport-open','airport-query','airport-select','save','resume-save','close','inspect','recover'] or execute != (action in ['run','open','medical-run','medical-open','medical-save','medical-close','medical-return','journey','airport-open','airport-query','airport-select','save','resume-save','close']):
            raise APIError('invoice_edit_action', '仅支持已适配的行程维护动作及inspect/recover只读')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', request_id):
            raise APIError('invoice_edit_request', '行程修改须稳定ASCII请求号')
        _, paths = self.resolve(case_id)
        registered = read_json(paths['case']).get('material_context', {}).get('invoice_edit_manifest')
        if not isinstance(registered, dict):
            raise APIError('invoice_edit_source', '先在本案登记出行人修改清单及SHA')
        path = Path(str(registered.get('path', '')))
        if not path.is_absolute() or not path.is_file() or path.suffix != '.json' or not any(path.resolve().is_relative_to(root) for root in self.material_roots):
            raise APIError('invoice_edit_source', '修改清单须在本案材料根内的已登记JSON')
        if hashlib.sha256(path.read_bytes()).hexdigest() != registered.get('sha256'):
            raise APIError('invoice_edit_source', '登记的修改清单SHA改变')
        manifest = read_json(path)
        if manifest.get('case_id') != case_id or manifest.get('expected_userid') != params.get('expected_userid'):
            raise APIError('invoice_edit_source', '修改清单须同案同账号')
        entries = [v for v in manifest.get('entries', []) if v.get('invoice_number') == params.get('invoice_number')]
        if len(entries) != 1:
            raise APIError('invoice_edit_source', '修改清单没有唯一目标')
        request = {**entries[0], 'schema':entries[0].get('schema',SCHEMA), 'case_id':case_id, 'expected_userid':params.get('expected_userid'), 'tab_id':params.get('tab_id')}
        try:
            self.material_path(request.get('source_path'))
            for evidence in request.get('evidence', []): self.material_path(evidence.get('path'))
            validate(request)
            if request['schema']==MEDICAL_SCHEMA and action not in ['medical-run','medical-open','medical-save','medical-close','medical-return','inspect','recover']:raise ValueError('医疗票当前只支持原生窗口检查')
            if action.startswith('medical-') and request['schema']!=MEDICAL_SCHEMA:raise ValueError('医疗入口须登记医疗原件')
        except (ValueError, KeyError, TypeError, OSError) as error:
            raise APIError('invoice_edit_source', str(error)) from error
        if action in ['medical-save','medical-run']:
            confirmed=read_json(paths['case']).get('material_context',{}).get('medical_insurance_type_confirmation',{})
            if confirmed.get('confirmed') is not True or confirmed.get('value')!='自费' or not confirmed.get('user_text') or {'invoice_code':request['invoice_code'],'invoice_number':request['invoice_number']} not in confirmed.get('invoices',[]):
                raise APIError('invoice_medical_confirmation','本案尚无此票医保类型的明确确认；不能从现金支付自行猜填参保险种')
        if (request['schema']==MEDICAL_SCHEMA and action in {'inspect','medical-run'}or request['schema']==SCHEMA and action in {'inspect','run'}):
            from finance_native_invoice_edit import command as medical_command
            return medical_command(self,case_id,request,action,execute,request_id,folder)
        extra = []
        if action == 'recover':
            prior = read_json(self.job_folder(case_id, params.get('job_id'))/'request.json')
            if prior.get('operation') != 'invoice_edit' or prior.get('case_id') != case_id or prior.get('parameters', {}).get('tab_id') != request['tab_id'] or prior.get('parameters', {}).get('invoice_number') != request['invoice_number']:
                raise APIError('invoice_edit_source', '恢复必须引用同案同票同标签原任务')
            original_folder=self.job_folder(case_id,params['job_id']);native_input=original_folder/('native-medical-input.json'if request['schema']==MEDICAL_SCHEMA else'native-travel-input.json')
            if native_input.is_file():
                status=self.result(case_id,params['job_id'])
                if status['status']in {'queued','running'}:raise APIError('invoice_edit_running','原医疗任务尚未停止，只查原结果')
                return [self.python,str(PROJECT/'tools/finance_native_invoice_edit.py'),'--input',str(native_input),'--output',str(output),'--recover']
            original = read_json(self.job_folder(case_id, params.get('job_id'))/'edit_request.json')
            if original.get('case_id') != case_id or original.get('tab_id') != request['tab_id'] or original.get('invoice_number') != request['invoice_number'] or original.get('expected_userid') != request['expected_userid']:
                raise APIError('invoice_edit_source', '原始请求身份或票号不符')
            try: request = validate(original)
            except (ValueError, OSError) as error: raise APIError('invoice_edit_source', str(error)) from error
            request_id = prior['request_id']
            if prior.get('parameters',{}).get('action')=='medical-run':
                from finance_invoice_edit import medical_workflow_recovery_source
                native=medical_workflow_recovery_source(self.job_folder(case_id,params.get('job_id')))
            else:
                native = read_json(self.job_folder(case_id, params.get('job_id'))/'native.json')
            if native.get('tab_id') != request['tab_id'] or not re.fullmatch(r'reimbursement-result-[a-f0-9]{32}',str(native.get('result_marker',''))):
                raise APIError('invoice_edit_source', '原任务没有可核对的结果标记')
            extra = ['--original-marker', native['result_marker']]
        elif params.get('job_id') is not None or params.get('artifact_id') is not None:
            raise APIError('invoice_edit_source', '仅recover接受原任务引用')
        if action in ['save','resume-save','airport-select','medical-save']:
            inspected, data, previous = self._typed_case_artifact(case_id, params.get('inspection_job_id'), params.get('inspection_artifact_id'), 'invoice_edit', ['recover'] if action=='resume-save' else ['inspect'])
            if previous.get('parameters', {}).get('tab_id') != request['tab_id']:
                raise APIError('invoice_edit_source', '保存只接受本标签的独立表单回执')
            from finance_invoice_edit import save_script, resume_save_script, airport_select_script, medical_save_script
            try: {'medical-save':medical_save_script,'save':save_script,'resume-save':resume_save_script,'airport-select':airport_select_script}[action](request, data, request_id)
            except (ValueError, KeyError, TypeError) as error: raise APIError('invoice_edit_source', str(error)) from error
            extra = ['--inspection', str(inspected)]
        elif params.get('inspection_job_id') is not None or params.get('inspection_artifact_id') is not None:
            raise APIError('invoice_edit_source', '仅save/airport-select接受独立表单回执')
        request_path = folder/'edit_request.json'
        atomic_json(request_path, request)
        return [self.python, str(PROJECT/'tools/finance_invoice_edit.py'), action, '--request', str(request_path),
                '--request-id', request_id, '--output', str(output)] + extra + (['--execute'] if execute else [])

    def _invoice_retry_command(self, case_id, params, folder, output, execute, request_id):
        from finance_invoice_retry import CONFIRM_ACTIONS, PLAN_ACTIONS, validate_request
        action, tab = params.get('action'), params.get('tab_id')
        reads = ['inspect', 'preview', 'readback', 'recover']
        writes = [*PLAN_ACTIONS, 'confirm']
        if action not in reads + writes:
            raise APIError('invoice_retry_action', '异常处理只支持inspect/preview/refresh/reidentify/cleanup/release/confirm/readback/recover')
        if execute != (action in writes):
            raise APIError('invoice_retry_execute', '刷新/重识别/清理/释放/确认须execute=true；检查/预览/回读/恢复须false')
        if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', request_id):
            raise APIError('invoice_retry_request_id', '异常处理使用1至80位ASCII字母数字/下划线/短横线稳定请求号')
        if not isinstance(tab, str) or not re.fullmatch(r'[0-9]+', tab):
            raise APIError('invoice_retry_request', '异常处理须明确当前数字tab_id字符串')
        plan_fields = {'plan_job_id', 'plan_artifact_id'}
        capture_fields = {'pool_job_id', 'pool_artifact_id', 'recognition_job_id', 'recognition_artifact_id'}
        inspect_fields = {'inspection_job_id', 'inspection_artifact_id'}
        fields = {
            'inspect': {'expected_userid', 'grid', 'target_guids', 'target_filecodes'},
            'preview': {'expected_userid', 'grid', 'planned_action', 'targets', 'source_job_id', 'source_artifact_id'} | capture_fields | inspect_fields,
            **{name: plan_fields for name in PLAN_ACTIONS},
            'confirm': plan_fields | inspect_fields | {'receipt_job_id', 'receipt_artifact_id'},
            'readback': plan_fields | capture_fields | {'receipt_job_id', 'receipt_artifact_id'}, 'recover': plan_fields | {'job_id', 'artifact_id'},
        }[action]
        if set(params) - {'action', 'tab_id'} - fields:
            raise APIError('invoice_retry_arguments', '参数与固定异常处理动作不符')
        cmd = [self.python, str(PROJECT/'tools/finance_invoice_retry.py'), action, '--output', str(output), '--bundle', str(self.resolve(case_id)[0])]

        def reference(prefix, operation, actions):
            path, value, previous = self._typed_case_artifact(case_id, params.get(prefix+'job_id'),
                params.get(prefix+'artifact_id'), operation, actions)
            if operation != 'invoice_sources' and previous['parameters'].get('tab_id') != tab:
                raise APIError('invoice_retry_source', '只接受同案同标签正式回执')
            if value.get('tab_id') is not None and value['tab_id'] != tab:
                raise APIError('invoice_retry_source', '原生回执标签与当前目标不同')
            return path, value, previous

        def captures(who):
            from finance_invoice_reconcile import grid_scope
            out = []
            for prefix, grid in [('pool_', '53'), ('recognition_', '113')]:
                path, value, previous = reference(prefix, 'invoice_verification', ['full-grid', 'recover'])
                try:
                    _, _, scope = grid_scope(value, grid, who)
                    if not scope['complete']:
                        raise ValueError('完整表范围不足：'+','.join(scope['incomplete_reasons']))
                except ValueError as error:
                    raise APIError('invoice_retry_capture', str(error)) from error
                out.append((path, value, previous))
            return out

        if action in ['inspect', 'preview']:
            who = params.get('expected_userid')
            if not isinstance(who, str) or not 1 <= len(who) <= 128 or who != who.strip():
                raise APIError('invoice_retry_identity', '须明确当前账号expected_userid，不接受空白或非字符串身份')
            request = {'case_id': case_id, 'tab_id': tab, 'expected_userid': who, 'grid': params.get('grid')}
            if request['grid'] not in ['53', '113']:
                raise APIError('invoice_retry_request', '异常处理grid须为53或113字符串')
            for key in ['target_guids', 'target_filecodes'] if action == 'inspect' else ['targets']:
                if key in params: request[key] = params[key]
            if action == 'preview': request['action'] = params.get('planned_action')
            try:
                request = validate_request(request)
                for key in ['target_guids', 'target_filecodes']:
                    values = request.get(key, [])
                    if len({x.lower() for x in values}) != len(values):
                        raise ValueError('目标GUID/filecode不能重复')
                if action == 'preview':
                    if request['action'] not in PLAN_ACTIONS:
                        raise ValueError('planned_action只支持refresh/reidentify/cleanup/release')
                    targets = request.setdefault('targets', [])
                    if not isinstance(targets, list) or len(targets) > 20:
                        raise ValueError('targets须为最多20个对象')
                    native_key = 'native_guid' if request['grid'] == '53' else 'filecode'
                    for target in targets:
                        if not isinstance(target, dict) or set(target) not in ({'invoice_number', 'source_sha256', native_key}, {'invoice_number', 'invoice_code', 'source_sha256', native_key}):
                            raise ValueError('每个target只接受完整票号、源SHA和对应原生GUID/filecode')
                        from invoice_identity import source_identity
                        source_identity({'invoice_number_candidates': [target['invoice_number']], 'invoice_code': target.get('invoice_code')}, True)
                        if len(target['invoice_number']) == 20 and 'invoice_code' in target:
                            raise ValueError('20位税票不接受医疗代码域')
                        for key, pattern in [('source_sha256', r'[a-f0-9]{64}'), (native_key, r'[a-fA-F0-9]{32}')]:
                            if not isinstance(target[key], str) or not re.fullmatch(pattern, target[key]):
                                raise ValueError('target票号、SHA或原生标识格式不符')
            except ValueError as error:
                raise APIError('invoice_retry_request', str(error)) from error
            request_path = folder/'retry_request.json'
            if action == 'inspect':
                atomic_json(request_path, request)
                return cmd + ['--request', str(request_path), '--request-id', request_id, '--native-http']
            if request['action'] == 'release':
                from finance_invoice_retry import registered_release_authorization
                try:
                    request['pool_release_authorization'] = registered_release_authorization(self.resolve(case_id)[1]['case'])
                except ValueError:
                    # 由正式预览输出ready=false和具体原因。
                    request['pool_release_authorization'] = None
            if 'source_job_id' in params or 'source_artifact_id' in params:
                source, manifest, _ = reference('source_', 'invoice_sources', ['manifest', 'audit'])
                if manifest.get('schema') == 'ustc-case-invoice-audit-v1': manifest = manifest.get('source_manifest')
                if not isinstance(manifest, dict) or manifest.get('schema') != 'ustc-case-invoice-sources-v1' or manifest.get('case_id') != case_id:
                    raise APIError('invoice_retry_source', '预览只接受同案已声明原件生成的正式来源manifest')
                provenance = {'kind': 'invoice_sources_artifact', 'job_id': params['source_job_id'], 'artifact_id': params['source_artifact_id']}
            else:
                _, paths = self.resolve(case_id)
                registered = read_json(paths['case']).get('material_context', {}).get('verification_manifest')
                if not isinstance(registered, dict) or not isinstance(registered.get('path'), str) or not Path(registered['path']).is_absolute() or not isinstance(registered.get('sha256'), str) or not re.fullmatch(r'[a-f0-9]{64}', registered['sha256']):
                    raise APIError('invoice_retry_source', '需source任务引用，或本案已登记verification_manifest绝对路径及SHA；不接受临时路径')
                source = Path(registered['path']).resolve()
                if not source.is_file() or source.suffix.lower() != '.json' or not any(source.is_relative_to(root) for root in self.material_roots):
                    raise APIError('invoice_retry_source', '已登记验证manifest须在声明材料根内且为JSON文件')
                if hashlib.sha256(source.read_bytes()).hexdigest() != registered['sha256']:
                    raise APIError('invoice_retry_source', '已登记验证manifest的实际SHA发生变化')
                manifest = read_json(source)
                if not isinstance(manifest, dict) or manifest.get('case_id') != case_id or manifest.get('expected_userid') != who or manifest.get('verification_only') is not True:
                    raise APIError('invoice_retry_source', '已登记验证manifest须同案、同预期账号且明确verification_only')
                provenance = {'kind': 'case_registered_verification_manifest', 'case_id': case_id,
                              'case_revision': self.revision(case_id), 'selected': False}
            if manifest.get('expected_userid') not in (None, who):
                raise APIError('invoice_retry_identity', '来源manifest与预期财务身份不同')
            manifest = {**manifest, 'expected_userid': who,
                        'formal_source_artifact': {**provenance, 'path': str(source),
                            'sha256': hashlib.sha256(source.read_bytes()).hexdigest()}}
            manifest.pop('native_upload_bindings',None)
            if request['action'] != 'release':
                from finance_native_upload import acknowledged_error_bindings
                bindings=acknowledged_error_bindings(self,case_id,who)
                if bindings:manifest['native_upload_bindings']=bindings
            for item in manifest.get('original_files', []): self.material_path(item.get('path'))
            (pool_path, pool, _), (recognition_path, recognition, _) = captures(who)
            inspection_path, inspection, _ = reference('inspection_', 'invoice_retry', ['inspect'])
            try:
                from finance_invoice_retry import preview
                preview(request, manifest, pool, recognition, inspection)  # 纯校验，不执行或覆盖最终计划。
            except (ValueError, KeyError, TypeError) as error:
                raise APIError('invoice_retry_preview', str(error)) from error
            source_path = folder/'retry_source_manifest.json'
            atomic_json(request_path, request)
            atomic_json(source_path, manifest)
            return cmd + ['--request', str(request_path), '--manifest', str(source_path),
                          '--pool', str(pool_path), '--recognition', str(recognition_path), '--inspection', str(inspection_path)]

        plan_path, plan, plan_request = reference('plan_', 'invoice_retry', ['preview'])
        if plan.get('case_id') != case_id or plan.get('request', {}).get('tab_id') != tab:
            raise APIError('invoice_retry_plan', '操作只接受同案同标签正式预览计划')
        if execute and action == 'confirm' and plan.get('action') != 'release':
            from operator_support import active_claim_holds
            if active_claim_holds(read_json(self.resolve(case_id)[1]['case'])):
                raise APIError('claim_on_hold', '本案由用户明确整单暂缓，不能执行异常清理或重识别确认')
        try:
            from finance_invoice_retry import validate_plan, verify_plan_evidence
            validate_plan(plan, action if action in PLAN_ACTIONS else None)
            if plan['action'] == 'release' and execute:
                from finance_invoice_retry import require_live_release_authorization
                require_live_release_authorization(plan, self.resolve(case_id)[1]['case'])
            verify_plan_evidence(plan)
            frozen_source = read_json(plan['inputs_evidence']['manifest']['path'])
            provenance = frozen_source.get('formal_source_artifact', {})
            if not provenance.get('path') or hashlib.sha256(Path(provenance['path']).read_bytes()).hexdigest() != provenance.get('sha256'):
                raise ValueError('正式来源manifest原回执SHA变化或缺少来源绑定')
        except (ValueError, KeyError, TypeError, OSError) as error:
            raise APIError('invoice_retry_plan', str(error)) from error
        plan_sha = hashlib.sha256(plan_path.read_bytes()).hexdigest()
        cmd += ['--plan', str(plan_path), '--plan-sha256', plan_sha]
        def source_action(prior, wanted):
            if plan.get('business_transport')=='native_http' and prior.get('parameters',{}).get('action')=='recover':
                original=self.job_folder(case_id,prior['parameters'].get('job_id'))
                prior=read_json(original/'request.json')
            return (prior.get('case_id')==case_id and prior.get('operation')=='invoice_retry'
                and prior.get('execute')is True and prior.get('parameters',{}).get('action')==wanted
                and prior['parameters'].get('tab_id')==tab
                and all(prior['parameters'].get(key)==params.get(key) for key in plan_fields))

        if action in PLAN_ACTIONS:
            try:
                from finance_invoice_retry import action_script
                action_script(plan, request_id)  # 只验证脚本能由固定合同生成，不执行浏览器。
            except (ValueError, KeyError, TypeError) as error:
                raise APIError('invoice_retry_plan', str(error)) from error
            return cmd + ['--request-id', request_id, '--execute']
        if action == 'readback':
            receipt_action = 'confirm' if plan['action'] in CONFIRM_ACTIONS else plan['action']
            receipt_path, receipt, prior = reference('receipt_', 'invoice_retry', [receipt_action, *(['recover'] if plan.get('business_transport')=='native_http' else [])])
            if not source_action(prior,receipt_action):
                raise APIError('invoice_retry_readback', '回读须引用同案同一计划已执行的正式动作回执；清理和重识别须完成confirm')
            captures_now = captures(plan['request']['expected_userid'])
            for label, (path, _, _) in zip(['pool', 'recognition'], captures_now):
                if str(path.resolve()) == str(Path(plan['inputs_evidence'][label]['path']).resolve()):
                    raise APIError('invoice_retry_readback', '回读须引用独立新完整查询，不能复用计划前基线')
                if hashlib.sha256(path.read_bytes()).hexdigest() == plan['inputs_evidence'][label]['sha256']:
                    raise APIError('invoice_retry_readback', '复制的旧基线也不能冒充独立回读')
                cmd += ['--'+label, str(path)]
            try:
                from finance_invoice_retry import readback
                readback(plan, captures_now[0][1], captures_now[1][1], receipt)
            except (ValueError, KeyError, TypeError) as error:
                raise APIError('invoice_retry_readback', str(error)) from error
            return cmd + ['--receipt', str(receipt_path), '--receipt-sha256', hashlib.sha256(receipt_path.read_bytes()).hexdigest()]
        if action == 'confirm':
            if plan['action'] not in CONFIRM_ACTIONS:
                raise APIError('invoice_retry_confirm', '确认只适用于同一cleanup、reidentify或release计划')
            receipt_path, receipt, prior = reference('receipt_', 'invoice_retry', [plan['action'], *(['recover'] if plan.get('business_transport')=='native_http' else [])])
            inspection_path, inspection, _ = reference('inspection_', 'invoice_retry', ['inspect'])
            if not source_action(prior,plan['action']):
                raise APIError('invoice_retry_confirm', '确认须引用本案同一计划已发起的清理或重识别正式回执')
            try:
                from finance_invoice_retry import validate_confirm_evidence
                validate_confirm_evidence(plan, receipt, inspection)
            except (ImportError, ValueError, KeyError, TypeError) as error:
                raise APIError('invoice_retry_confirm', str(error)) from error
            return cmd + ['--receipt', str(receipt_path), '--receipt-sha256', hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
                          '--inspection', str(inspection_path), '--request-id', request_id, '--execute']
        if params.get('artifact_id') is not None:
            _, receipt, prior = reference('', 'invoice_retry', writes)
        else:
            # 超时可能早于任何回执落盘。原job请求本身绑定意图；此分支仅查原marker。
            original_folder = self.job_folder(case_id, params.get('job_id'))
            original_status = self.result(case_id, params['job_id'])
            if original_status.get('status') not in ['unknown', 'failed']:
                raise APIError('invoice_retry_recovery', '无回执恢复只适用于已结束且失败或结果未知的原动作job')
            prior = read_json(original_folder/'request.json')
            old = prior.get('parameters', {})
            if prior.get('case_id') != case_id or prior.get('operation') != 'invoice_retry' or old.get('action') not in writes or old.get('tab_id') != tab:
                raise APIError('invoice_retry_recovery', '无回执恢复须为同案同标签的原正式动作job')
        if prior.get('execute') is not True or any(prior['parameters'].get(key) != params.get(key) for key in plan_fields):
            raise APIError('invoice_retry_recovery', '恢复只引用本案同一计划的原动作job，不重发或换请求号')
        original_id = prior.get('request_id')
        if not isinstance(original_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', original_id):
            raise APIError('invoice_retry_recovery', '原正式动作缺少可核对的稳定请求号')
        if plan.get('business_transport')=='native_http':
            native=self.job_folder(case_id,params['job_id'])/'native.json'
            if not native.is_file():raise APIError('invoice_retry_recovery','原运行时回执尚未落盘；保留原job，只查其状态')
            cmd += ['--original-runtime',str(native),'--original-runtime-sha256',hashlib.sha256(native.read_bytes()).hexdigest(),
                    '--original-action',prior['parameters']['action']]
        return cmd + ['--request-id', original_id]

    def _invoice_selection_command(self, case_id, params, folder, output, execute, request_id):
        from invoice_selection import validate_request
        action, tab = params.get('action'), params.get('tab_id')
        if action not in ['preview', 'apply', 'readback', 'recover']:
            raise APIError('invoice_selection_action', '选票支持preview/apply/readback/recover')
        if not isinstance(tab, str) or not re.fullmatch(r'[0-9]+', tab):
            raise APIError('tab_id_required', '选票须明确本次数字标签ID')
        fields = {'preview': {'source_job_id', 'source_artifact_id', 'audit_refs', 'selectors', 'mode', 'grid', 'serial',
                             'expected_userid', 'expected_before_guids', 'snapshot_job_id', 'snapshot_artifact_id'},
                  'apply': {'preview_job_id', 'preview_artifact_id'},
                  'readback': {'preview_job_id', 'preview_artifact_id', 'snapshot_job_id', 'snapshot_artifact_id'},
                  'recover': {'job_id', 'artifact_id'}}[action]
        if set(params)-{'action', 'tab_id'}-fields:
            raise APIError('invoice_selection_arguments', '参数与固定选票动作不符')
        if execute != (action == 'apply'):
            raise APIError('invoice_selection_execute', '只有apply要求明确execute=true；preview/readback/recover均为false')
        if action == 'recover':
            original=self.job_folder(case_id,params.get('job_id'));original_request=read_json(original/'request.json')
            intent=original/'selection-intent.json'
            if intent.is_file():
                status=self.result(case_id,params['job_id'])
                if (original_request.get('operation')!='invoice_selection' or original_request.get('parameters',{}).get('action')!='apply'
                    or original_request.get('execute')is not True or original_request['parameters'].get('tab_id')!=tab or status['status']in {'queued','running'}):
                    raise APIError('invoice_selection_recovery','只恢复原同案、同tab已停止的冻结选择任务')
                if params.get('artifact_id')is not None:self.artifact(case_id,params['job_id'],params['artifact_id'])
                return [self.python,str(PROJECT/'tools/finance_native_selection.py'),'--intent',str(intent),
                    '--intent-sha256',hashlib.sha256(intent.read_bytes()).hexdigest(),'--output',str(output)]
            source, receipt, previous = self._typed_case_artifact(case_id, params.get('job_id'), params.get('artifact_id'), 'invoice_selection', ['preview', 'apply', 'readback'])
            body = receipt.get('result') if isinstance(receipt, dict) else None
            marker = body.get('result_marker') if isinstance(body, dict) else None
            if receipt.get('tab_id') != tab or previous['parameters'].get('tab_id') != tab or not isinstance(marker, str) or not re.fullmatch(r'reimbursement-result-[a-f0-9]{32}', marker):
                raise APIError('invoice_selection_recovery', '恢复引用原生子回执同标签原marker，不接受聚合结果或重发')
            return [self.python, str(PROJECT/'tools/finance_invoice_verification.py'), 'recover', '--receipt', str(source), '--output', str(output), '--tab-id', tab]
        cmd = [self.python, str(PROJECT/'tools/invoice_selection.py'), action, '--output', str(output)]
        cmd += ['--bundle',str(self.resolve(case_id)[0]),'--native-http']
        if action == 'preview':
            source, manifest, _ = self._typed_case_artifact(case_id, params.get('source_job_id'), params.get('source_artifact_id'), 'invoice_sources', ['manifest', 'audit'])
            if manifest.get('schema') == 'ustc-case-invoice-audit-v1':
                manifest = manifest.get('source_manifest')
                source = folder/'selection_source_manifest.json'
                atomic_json(source, manifest)
            if not isinstance(manifest, dict) or manifest.get('schema') != 'ustc-case-invoice-sources-v1' or manifest.get('case_id') != case_id:
                raise APIError('invoice_selection_source', '只接受同案已声明候选生成的正式来源清单')
            audit_refs = params.get('audit_refs')
            if not isinstance(audit_refs, list) or not 1 <= len(audit_refs) <= 20:
                raise APIError('invoice_selection_audits', '须给1至20份同案正式audit回执引用')
            if len({json.dumps(ref, sort_keys=True) for ref in audit_refs}) != len(audit_refs):
                raise APIError('invoice_selection_audits', '审核回执引用不能重复')
            audits = []
            for ref in audit_refs:
                if not isinstance(ref, dict) or set(ref) != {'job_id', 'artifact_id'}:
                    raise APIError('invoice_selection_audits', 'audit_refs仅接受job_id/artifact_id')
                audit, data, _ = self._typed_case_artifact(case_id, ref['job_id'], ref['artifact_id'], 'invoice_sources', ['audit'])
                if data.get('schema') != 'ustc-case-invoice-audit-v1' or data.get('case_id') != case_id or data.get('profile') != 'ustc' or data.get('source_bindings_verified') is not True:
                    raise APIError('invoice_selection_audits', '审核须为同案候选原字节SHA绑定的ustc正式回执')
                audited_sources = {r['sha256']: r['path'] for r in (data.get('source_manifest') or {}).get('original_files', [])}
                if not isinstance(data.get('reports'), list) or not data['reports'] or any(not isinstance(r, dict) or audited_sources.get(r.get('sha256')) != r.get('path') for r in data['reports']):
                    raise APIError('invoice_selection_audits', '审核报告path/SHA与正式声明来源不符')
                audits.append(audit)
            selectors = params.get('selectors')
            if not isinstance(selectors, list) or len(selectors) > 20:
                raise APIError('invoice_selection_selectors', '每批最多20个条件，replace可明确空列表')
            request = {'case_id': case_id, 'tab_id': tab, 'grid': params.get('grid', '53'),
                       'mode': params.get('mode', 'append'), 'selectors': selectors}
            for key in ['serial', 'expected_userid', 'expected_before_guids']:
                if key in params: request[key] = params[key]
            if 'expected_userid' in request and (not isinstance(request['expected_userid'], str) or not 1 <= len(request['expected_userid']) <= 128):
                raise APIError('invoice_selection_selectors', 'expected_userid须为原生身份字符串')
            if not params.get('snapshot_job_id'):
                _,native_paths=self.resolve(case_id)
                form=read_json(native_paths['form'])
                request['expected_userid']=request.get('expected_userid')or manifest.get('expected_userid')or form.get('expected_userid')or os.environ.get('REIMBURSEMENT_EXPECTED_USERID')
            try: request = validate_request(request)
            except ValueError as error: raise APIError('invoice_selection_selectors', str(error)) from error
            if request['grid'] == '1669':
                _, paths = self.resolve(case_id)
                if request.get('serial') != read_json(paths['form']).get('serial'):
                    raise APIError('invoice_selection_serial', '1669须为本案已登记真实单号')
            request_path = folder/'selection_request.json';atomic_json(request_path, request)
            cmd += ['--request', str(request_path), '--case-manifest', str(source), '--audit-receipts', *map(str, audits)]
        else:
            preview, plan, previous = self._typed_case_artifact(case_id, params.get('preview_job_id'), params.get('preview_artifact_id'), 'invoice_selection', ['preview'])
            if plan.get('schema') != 'ustc-invoice-selection-v1' or plan.get('case_id') != case_id or plan.get('request', {}).get('tab_id') != tab or previous['parameters'].get('tab_id') != tab:
                raise APIError('invoice_selection_preview', '引用同案同标签正式preview的原始计划')
            if action == 'apply':
                if plan.get('apply_ready') is not True or not (plan.get('business_transport')=='native_http' and plan.get('local_selection_available')is True and plan.get('local_context_unbound')is True or plan.get('selection_available')is True and plan.get('context_available')is True):
                    raise APIError('invoice_selection_not_ready', '候选预览缺真实勾选或上下文，不可apply')
                if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', request_id):
                    raise APIError('invoice_selection_request_id', 'apply请求号须为1至80位ASCII字母数字/下划线/横线')
                cmd += ['--execute', '--request-id', request_id]
            cmd += ['--preview', str(preview), '--preview-sha256', hashlib.sha256(preview.read_bytes()).hexdigest()]
        if 'snapshot_job_id' in params or 'snapshot_artifact_id' in params:
            snapshot, data, previous = self._typed_case_artifact(case_id, params.get('snapshot_job_id'), params.get('snapshot_artifact_id'), 'invoice_verification', ['snapshot', 'surface', 'recover','full-grid'])
            if data.get('tab_id') != tab or previous['parameters'].get('tab_id') != tab:
                raise APIError('invoice_selection_snapshot', '来源snapshot须为同案同标签正式只读回执')
            cmd += ['--snapshot', str(snapshot)]
        return cmd

    def _invoice_verification_command(self, case_id, parameters, folder, output):
        action = parameters.get('action')
        if action not in ['snapshot', 'full-grid', 'surface', 'surface-plan', 'read-detail', 'view', 'query-used', 'recover']:
            raise APIError('unsupported_invoice_verification', '只支持snapshot/full-grid/surface/surface-plan/read-detail/view/query-used/recover静默只读能力')
        tab = parameters.get('tab_id')
        if not isinstance(tab, str) or not re.fullmatch(r'[0-9]+', tab):
            raise APIError('tab_id_required', '发票查询必须传本次tabs查到的当前数字tab_id')
        fields = {'snapshot': set(), 'full-grid': {'grid', 'expected_userid'}, 'surface': set(), 'view': {'view', 'expected_userid'}, 'query-used': {'invoice_numbers'},
                  'recover': {'job_id', 'artifact_id'},
                  'surface-plan': {'job_id', 'artifact_id', 'operation_key'},
                  'read-detail': {'job_id', 'artifact_id', 'operation_key'}}[action]
        if set(parameters) - {'action', 'tab_id'} - fields:
            raise APIError('invoice_verification_arguments', '参数与只读发票查询动作不匹配')
        cmd = [self.python, str(PROJECT/'tools/finance_invoice_verification.py'), action,
               '--output', str(output)]
        if action == 'full-grid':
            if parameters.get('grid') not in ['53', '113', '101']:
                raise APIError('invoice_verification_grid', '完整回读只接受53、113或101字符串表号')
            who = parameters.get('expected_userid')
            if not isinstance(who, str) or not 1 <= len(who) <= 128 or who != who.strip():
                raise APIError('invoice_verification_identity', '完整回读须明确当前expected_userid')
            cmd += ['--grid', parameters['grid'], '--expected-userid', who, '--case-id',case_id]
        if action == 'surface':
            return [self.python, str(PROJECT/'tools/finance_surface.py'), 'snapshot', '--output', str(output)]
        if action in ['surface-plan', 'read-detail']:
            from finance_surface import detail_script, make_plan
            source, provenance = self._finance_surface_source(case_id, parameters, tab)
            try:
                if action == 'read-detail':
                    detail_script(read_json(source), parameters.get('operation_key'), case_id, tab)
                else:
                    make_plan(read_json(source), parameters.get('operation_key'), case_id, tab, provenance)
            except ValueError as error:
                raise APIError('finance_surface_operation', str(error)) from error
            return [self.python, str(PROJECT/'tools/finance_surface.py'),
                    'detail' if action == 'read-detail' else 'plan', '--receipt', str(source),
                    '--operation-key', parameters['operation_key'], '--case-id', case_id,
                    '--source-job-id', parameters['job_id'], '--source-artifact-id', parameters['artifact_id'],
                    '--output', str(output)]
        if action == 'view':
            if parameters.get('view') not in ['home', 'used', 'recognition', 'pool', 'drafts', 'in-progress', 'awaiting-approval','all-bills']:
                raise APIError('invoice_verification_view', '只支持home/used/recognition/pool/drafts/in-progress原生只读视图')
            cmd.append(parameters['view'])
            if 'expected_userid' in parameters:
                who = parameters['expected_userid']
                if not isinstance(who, str) or not re.fullmatch(r'[A-Za-z0-9_.@-]{1,80}', who):
                    raise APIError('invoice_verification_identity', '原生导航expected_userid须为已核对的ASCII账号')
                cmd += ['--expected-userid', who]
        elif action == 'query-used':
            numbers = parameters.get('invoice_numbers')
            if not isinstance(numbers, list) or not 1 <= len(numbers) <= 6 or any(
                    not isinstance(n, str) or not re.fullmatch(r'[0-9]{20}', n) for n in numbers):
                raise APIError('invoice_verification_numbers', '每批1至6个20位字符串票号，不接受数字类型')
            if len(set(numbers)) != len(numbers):
                raise APIError('invoice_verification_numbers', '同批票号不能重复')
            numbers_path = folder/'invoice_numbers.json'
            atomic_json(numbers_path, numbers)
            cmd += ['--numbers', str(numbers_path)]
        elif action == 'recover':
            prior_job = parameters.get('job_id')
            prior_artifact = parameters.get('artifact_id')
            if not isinstance(prior_job, str) or not isinstance(prior_artifact, str):
                raise APIError('invoice_verification_recovery', '恢复必须引用本案旧job_id和artifact_id')
            source = self.artifact(case_id, prior_job, prior_artifact)
            request_file = self.job_folder(case_id, prior_job)/'request.json'
            if source.suffix != '.json' or not request_file.is_file():
                raise APIError('invoice_verification_recovery', '只接受本案发票查询任务的JSON原回执')
            previous = read_json(request_file)
            old_parameters = previous.get('parameters') if isinstance(previous, dict) else None
            if not isinstance(old_parameters, dict) or previous.get('operation') != 'invoice_verification' or old_parameters.get('action') not in ['snapshot', 'full-grid', 'surface', 'read-detail', 'view', 'query-used']:
                raise APIError('invoice_verification_recovery', '原回执必须来自同一能力的查询任务，不能重放其他动作')
            receipt = read_json(source)
            body = receipt.get('result') if isinstance(receipt, dict) else None
            marker = body.get('result_marker') if isinstance(body, dict) else None
            if not isinstance(receipt, dict) or receipt.get('tab_id') != tab or old_parameters.get('tab_id') != tab or not isinstance(marker, str) or not re.fullmatch(r'reimbursement-result-[a-f0-9]{32}', marker):
                raise APIError('invoice_verification_recovery', '原回执必须含同标签有效标记；不猜标记、不重发查询')
            cmd += ['--receipt', str(source)]
        return cmd
