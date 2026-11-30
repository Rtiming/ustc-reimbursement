"""把现有批量入口的结果翻译成问题回传合同。

只追加run_report，不改各入口既有的字段、状态和恢复语义。入口继续用自己的状态词，
这里集中维护“这个状态是哪一步、为什么、下一步怎么办”，新状态要在这里登记。
合同见docs/工程规范.md。
"""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import re
import sys

from run_report import BLOCKED, COMPLETE, ERROR, PARTIAL, RunReport, format_lines, write_json

# 状态 -> (环节, 原因, 下一步)。原因只在系统原话不是人话时才用。
ROW_RULES = {
    'held_not_printable': ('学校打印检查', '学校不允许打印这一单', '按学校提示处理后重跑本批打印'),
    'held_waiting_approval': ('学校打印检查', '这一单还在审批中', '审批完成后重跑本批打印'),
    'held_original_task': ('原任务核对', '这一单的原任务结果未知，没有重发', '先按report_path核对原任务，确认后沿相同参数重跑，不换请求号'),
    'held_not_attempted': ('批次执行', '批次在这一单之前已停止，这一单未开始', '先处理前面的问题，重跑后已完成的会复用'),
    'held_not_found': ('读取本人清单', '本人列表里找不到原单', '确认单号和当前登录账号'),
    'held_draft': ('读取单据状态', '单据仍是草稿', '完成准备并提交后再导出'),
    'held_inputs': ('检查本案输入', '本案参数还不完整', '按缺项补齐后重跑'),
    'held_missing_inputs': ('检查本案输入', '本案参数还不完整', '按缺项补齐后重跑'),
    'held_materials': ('学校确认页', '学校确认页提示材料有错', '按原票用途和明白纸逐项补齐后重跑'),
    'held_promise_acknowledgement': ('报销承诺确认', '本案普通报销承诺还没确认', '确认本案承诺后重跑'),
    'held_native_information': ('学校确认页', '学校提示还需要补充信息', '按学校提示补齐后重跑'),
    'held_native_contract': ('学校接口', '学校接口返回与工具约定不符', '看系统原话；重复出现需要更新工具'),
    'held_original_pending': ('保存结果核对', '原保存结果未知，已保留待核，没有重发', '按overview给的interface_recovery核对原单'),
    'held_native_binding': ('读取本人清单', '完整清单未匹配本案单号及金额', '核对单号、金额和当前账号'),
    'held_native_state': ('读取单据状态', '单据处于工具不办理的状态', '到财务系统查看这一单的实际状态'),
    'held_returned_after_approval': ('读取单据状态', '单据审批后被退回', '按退回原因处理后重新提交'),
    'held_missing_contact': ('检查联系人资料', '这一单缺联系人资料', '补核联系人后重跑'),
    'held_category_review': ('票据类别复核', '票据类别还需要人工复核', '完成类别复核后重跑'),
    'held_interface_recovery': ('接口恢复核对', '换页恢复后还需回读原单', '按overview给的interface_recovery核对原单'),
    'held_read_only_interface': ('提交前检查', '当前接口只读，这一单不能在此提交', '到支持写入的入口办理'),
    'held_existing_workflow': ('读取单据状态', '这一单已有在途流程，没有重复办理', '查看原流程的进度'),
    'held_by_user': ('本人安排', '按本人安排暂缓', '需要办理时解除暂缓后重跑'),
    'held_review': ('人工复核', '这一单还需要人工复核', '完成复核后重跑'),
    'stopped_verify_original': ('原任务核对', '运行中出错，已停止并保留现场，没有继续其他单', '先按回执核对原任务，确认后再重跑'),
    'stopped_with_original_preserved': ('办理', '运行中出错，已保留现场', '先按report_path核对，不开始新案'),
    'stopped_before_create': ('建单前检查', '建单前的检查没通过，未建单', '按原因修正后重跑'),
    'stopped_inspect_before_retry': ('重试前检查', '重试前需要先核对原结果', '先核对原结果，确认后重跑'),
    'stopped_batch': ('批次执行', '批次已停止', '看原因处理后重跑'),
    'isolated_case_error': ('办理这一单', '这一单出错，已隔离，其他单继续', '看系统原话处理后重跑这一单'),
    'verification_required': ('本人验证', '需要本人输入短信验证码', '本人完成验证后按原命令接续'),
    'draft_partially_filled_missing_payment': ('填写支付信息', '支付信息缺失，只填了部分内容', '补齐收款信息后重跑'),
    'draft_filled_system_material_gaps': ('学校材料检查', '单已填好，学校提示有材料差项', '按差项补齐后再进入下一步'),
    'submission_preflight_rejected': ('提交前检查', '提交前检查没通过，未提交', '按原因修正后重跑'),
    'preclick_refusal_recorded': ('提交前检查', '提交前被拒绝，未提交', '按原因修正后重跑'),
}
# 单步任务的业务环节名，未登记的操作直接显示操作名。
OPERATION_STAGES = {'stage': '填写单据', 'invoice': '发票操作', 'correction': '修正单据', 'submission': '提交单据', 'access': '登录与开页',
                    'pdf_export': 'PDF导出', 'business': '读取业务数据', 'tabs': '读取浏览器标签', 'read_system': '读取系统页面',
                    'record_result': '登记结果', 'scan': '扫描材料', 'check': '检查本案', 'invoice_selection': '选择发票', 'invoice_retry': '发票重试或清理',
                    'invoice_edit': '修改发票', 'invoice_verification': '发票验真', 'expense_amount': '填写报销金额', 'material_intake': '材料归档',
                    'material_ocr': '材料识别', 'print_batch': '批量打印', 'bill_batch': '批量导出'}
DEFAULT_ROW_RULE = ('办理这一单', '这一单未完成', '看系统原话；不清楚就把最近结果.json发给维护人')
PROBLEM_PREFIXES = ('held_', 'stopped_', 'isolated_')

# 整批级状态：这些状态下即使部分单已完成，也要操作者先处理。
STATE_RULES = {
    'original_task_needs_readback': ('原任务核对', '运行中断，原任务结果未知，没有重发', '先读report_path和原job核对，恢复时沿相同选项，不换请求号'),
    'interface_recovery_needs_readback': ('接口恢复核对', '换页恢复后还需回读原单', '按overview给的interface_recovery核对原单'),
    'recover_original_before_batch': ('批次开始前检查', '所选案有原任务未结束或待回读写入', '先恢复原任务，再开始其他案'),
    'verify_existing_blocked': ('只读核验前检查', '本批有单据缺单号或付款参数', '补齐后重跑verify'),
    'stopped_verify_original': ('原任务核对', '运行中出错，已停止并保留现场', '先按回执核对原任务，确认后再重跑'),
    'stopped_with_original_preserved': ('办理', '运行中出错，已保留现场', '先按report_path核对，不开始新案'),
    'verification_required': ('本人验证', '需要本人输入短信验证码', '本人完成验证后按原命令接续'),
    'batch_workflow_unavailable': ('批次流程', '共享批次流程未接通，未执行财务动作', '检查工具版本后重跑'),
    'material_job_unknown': ('材料归档', '材料任务结果未知', '按report_path查原任务，不重新提交'),
    'material_job_failed': ('材料归档', '材料任务失败', '看原任务日志，修正后重跑'),
    'original_snapshot_only': ('材料归档', '只有原快照，复核没有通过', '核对原快照和回执'),
    'case_creation_required': ('材料归档', '案件还不存在', '确认案件后加--create-case重跑'),
}
BLOCKING_STATES = frozenset(STATE_RULES)
CHILD_RESULTS = ('approval', 'system_pdfs', 'list_export', 'attachments')
EXCEPTION_STAGES = (('print_', '打印批次检查'), ('batch_', '批次检查'), ('workflow_', '流程检查'), ('registered_', '登记入口检查'),
                    ('materials_', '材料检查'), ('contact', '联系人检查'))


def _is_problem(status):
    return isinstance(status, str) and (status in ROW_RULES or status.startswith(PROBLEM_PREFIXES))


def _raw_reason(row):
    for key in ('issue', 'error', 'school_message', 'message'):
        if row.get(key):
            return str(row[key])
    for key in ('issues', 'needed_inputs', 'blocked_reasons'):
        value = row.get(key)
        if isinstance(value, dict):
            value = [str(v) for v in value.values() if str(v or '').strip()]
        if isinstance(value, list) and value:
            return '；'.join(str(v) for v in value)
    return ''


def _readable(text):
    # 系统原话已是中文就直接用；错误码交给规则里的说明。
    return bool(text) and bool(re.search(r'[一-鿿]', text)) and not re.match(r'[A-Z_]{6,}', text)


def explain_row(row):
    """给单行结果定位环节、原因、下一步；不是问题时返回None。"""
    status = row.get('status')
    if not _is_problem(status):
        return None
    stage, reason, next_step = ROW_RULES.get(status, DEFAULT_ROW_RULE)
    raw = _raw_reason(row)
    return {'stage': row.get('stage') or stage, 'reason': raw if _readable(raw) else reason, 'next_step': next_step, 'original': raw or status}


def _label(row):
    parts = [row.get('case_id'), row.get('serial'), str(row.get('summary') or '')[:24]]
    return ' '.join(str(p) for p in parts if p)


def _iter_rows(result):
    yield from (r for r in result.get('results') or [] if isinstance(r, dict))
    for key in CHILD_RESULTS:
        child = result.get(key)
        if isinstance(child, dict):
            yield from (r for r in child.get('results') or [] if isinstance(r, dict))


def _run_level(result):
    state = result.get('state')
    failed = result.get('ok') is False or state in BLOCKING_STATES
    if not failed:
        return None
    stage, reason, next_step = STATE_RULES.get(state, ('运行', '本批未完成', '看report_path；不清楚就把最近结果.json发给维护人'))
    raw = str(result.get('error') or '')
    return {'stage': stage, 'reason': raw if _readable(raw) else reason, 'next_step': next_step,
            'original': ' '.join(x for x in (result.get('error_code'), raw, state) if x)}


def build_report(report, result, execute):
    """把结果写进RunReport的problems，返回status和计数。"""
    rows = list(_iter_rows(result))
    problem_rows = 0
    for row in rows:
        explained = explain_row(row)
        if explained:
            problem_rows += 1
            report.add_problem(explained['stage'], explained['reason'], explained['next_step'], item=_label(row),
                               category=row.get('status', ''), original=explained['original'])
    seen = {p['item'] for p in report.problems}
    for key in [None, *CHILD_RESULTS]:
        holder = result if key is None else result.get(key)
        issues = holder.get('issues') if isinstance(holder, dict) else None
        for issue in issues if isinstance(issues, list) else []:
            if isinstance(issue, dict) and _label(issue) not in seen and _raw_reason(issue):
                report.add_problem('办理', _raw_reason(issue), '看系统原话处理后重跑', item=_label(issue), original=issue.get('error_code') or '')
    if not execute:
        # 预览不办事，但缺什么要说清楚。
        for item in result.get('documents') or []:
            if isinstance(item, dict) and item.get('ready_for_draft') is False and item.get('needed_inputs'):
                report.add_problem('检查本案输入', _raw_reason({'needed_inputs': item['needed_inputs']}), '按缺项补齐后重跑', item=_label(item), category='needed_inputs')
    run_level = _run_level(result)
    if run_level and (not report.problems or result.get('state') in BLOCKING_STATES and problem_rows == 0):
        report.add_problem(run_level['stage'], run_level['reason'], run_level['next_step'], category=str(result.get('state') or ''), original=run_level['original'])
    done = len(rows) - problem_rows
    if result.get('state') in BLOCKING_STATES or (report.problems and done == 0 and result.get('ok') is False):
        status = BLOCKED
    elif report.problems:
        status = PARTIAL if done or not rows or execute is False else BLOCKED
    elif result.get('ok') is False:
        status = BLOCKED
    else:
        status = COMPLETE
    processed = sum(r.get('status') == 'processed_not_printed' for r in rows)
    return status, {'total': len(rows), 'done': done, 'problems': problem_rows, 'processed_skipped': processed}


def _outputs(result):
    outputs = {key: result[key] for key in ('report_path', 'receipt_root') if result.get(key)}
    delivery = result.get('delivery')
    if isinstance(delivery, dict):
        outputs.update({key: delivery[key] for key in ('merged_pdf', 'receipt', 'output_directory') if delivery.get(key)})
    return outputs


def _store(root, entry, phase, value):
    if not isinstance(root, (str, Path)):
        return
    base = Path(root) / '.local' / 'run-reports'
    write_json(base / '最近结果.json', value)
    write_json(base / ('%s-%s.json' % (entry, phase)), value)


def attach(result, *, entry, phase, execute, root):
    """给结果追加run_report；预览只放在内存里，不覆盖最近一次真实运行的结果。"""
    if not isinstance(result, dict) or 'run_report' in result:
        return result
    report = RunReport(entry, str(phase), Path('.'))
    status, counts = build_report(report, result, execute)
    if execute is not True and not report.problems:
        # 状态查询和预览没事可报就原样透传，输出不多一个字段。
        return result
    summary = '共%d项：完成%d，有问题%d' % (counts['total'], counts['done'], counts['problems'])
    if counts['processed_skipped']:
        summary += '（其中已处理未打印%d）' % counts['processed_skipped']
    value = _finish(report, status, summary, counts, _outputs(result), executed=execute is True)
    result['run_report'] = value
    if execute is True:
        _store(root, entry, phase, value)
    return result


def _finish(report, status, summary, counts, outputs, **details):
    # 写盘由_store统一负责，这里只生成内容。
    report.latest_path = None
    return report.finish(status, summary=summary, counts=counts, outputs=outputs, **details)


def reported(entry, phase, execute, root, call):
    """包住一个入口：正常结果追加run_report，异常写结果文件后原样抛出。"""
    try:
        result = call()
    except Exception as error:
        if execute is not True:
            # 预览被拒绝只是参数问题，沿用原有的错误输出，不写结果文件。
            raise
        code = str(getattr(error, 'code', '') or '')
        known = isinstance(error, ValueError)
        stage = next((label for prefix, label in EXCEPTION_STAGES if code.startswith(prefix)), '运行')
        report = RunReport(entry, str(phase), Path('.'))
        if known:
            report.add_problem(stage, str(error), '按原因修正参数或本批登记后重跑', category=code, original=code)
        else:
            report.add_problem('运行', '程序内部错误', '把最近结果.json发给维护人', category=type(error).__name__, original=repr(error))
        value = _finish(report, BLOCKED if known else ERROR, str(error)[:200], {}, {}, executed=execute is True)
        error.run_report = value
        _store(root, entry, phase, value)
        raise
    return attach(result, entry=entry, phase=phase, execute=execute, root=root)


def native_job_problem(envelope, request):
    """Surface a completed adapter failure without treating process completion as business success."""
    if not isinstance(envelope, dict):
        return None
    body = envelope.get('result', {})
    if (envelope.get('phase') != 'script_completed' or not isinstance(body, dict)
            or body.get('ok') is not False or not isinstance(body.get('error'), str)):
        return None
    parameters = request.get('parameters') or {}
    action = parameters.get('stage') or parameters.get('action') or body.get('action', '')
    stage = {'funding': '保存经费', 'payments': '保存收款信息', 'pre-review': '保存预审人',
             'basic': '保存基本信息'}.get(action, OPERATION_STAGES.get(request.get('operation'), '办理单据'))
    responses = body.get('responses', [])
    original = responses[-1].get('text') if responses and isinstance(responses[-1], dict) else None
    original = original or body.get('school_response') or body['error']
    confirmation = action == 'funding' and isinstance(original, str) and original.startswith('afterjslocal(dialog:多项目推荐报错;')
    reason = '学校要求确认所选经费，正式保存尚未核对' if confirmation else '工具收到业务异常，本步骤尚未完成'
    next_step = '先独立回读原单，按学校提示或工具缺陷接续原任务，不重发未知写入'
    if body['error'].startswith('CATEGORIES_API_PREVIEW_CHANGED:'):
        try:
            shape = json.loads(body['error'].split(':',1)[1])
        except ValueError:
            shape = {}
        if shape.get('project') is False or shape.get('budget') is False:
            stage, reason = '提交前经费核对', '学校确认页缺少有效经费或预算，不能确认提交就绪'
            next_step = '修复原单经费保存后，再回读同单确认正文，不新建报销单'
    return {'stage': stage, 'reason': reason, 'original': original, 'code': body['error'], 'next_step': next_step}


def attach_job(result, request):
    """单步任务失败或结果未知时回传环节和下一步；成功结果不多字段。"""
    status = result.get('status')
    if status not in ('failed', 'unknown') and not result.get('business_problem'):
        return result
    operation = request.get('operation') or result.get('operation') or '任务'
    action = (request.get('parameters') or {}).get('action') or (request.get('parameters') or {}).get('stage')
    stage = OPERATION_STAGES.get(operation, str(operation)) + ('（%s）' % action if action else '')
    raw = str(result.get('error') or '')
    last = next((line.strip() for line in reversed(raw.splitlines()) if line.strip()), '')
    if status == 'unknown':
        reason, next_step = '任务结果未知，没有重发', result.get('next') or '先独立回读原单，不换request_id重试，也不删除锁'
    else:
        reason, next_step = (last[:200] if _readable(last) else '任务失败'), result.get('next') or '看系统原话修正后，用新的request_id重跑'
    business = result.get('business_problem')
    if business:
        stage, reason, next_step, raw = (business[key] for key in ('stage','reason','next_step','original'))
    report = RunReport('job', str(operation), Path('.'))
    report.add_problem(stage, reason, next_step, item=str(result.get('case_id') or ''), category=str(business.get('code') if business else result.get('error_code') or status), original=raw)
    result['run_report'] = _finish(report, BLOCKED, reason, {}, {'job_id': result.get('job_id')}, executed=bool(request.get('execute')))
    return result


class _Tee(io.TextIOBase):
    def __init__(self, target):
        self.target, self.seen = target, []

    def write(self, text):
        self.seen.append(text)
        return self.target.write(text)

    def flush(self):
        self.target.flush()


def _last_json(text):
    stripped = text.strip()
    candidates = [stripped] + [line.strip() for line in reversed(stripped.splitlines()) if line.strip().startswith('{')]
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def reported_main(entry, phase, main, *, root, execute=True, next_step=None):
    """给独立脚本接上回传：stdout和退出码完全不变，问题另写结果文件和stderr。"""
    tee = _Tee(sys.stdout)
    report = RunReport(entry, str(phase), Path('.'))
    try:
        with contextlib.redirect_stdout(tee):
            code = main()
    except SystemExit as stop:
        code = stop.code
    except Exception as error:
        report.add_problem('运行', '程序内部错误' if not isinstance(error, ValueError) else str(error), next_step or '把最近结果.json发给维护人',
                           category=type(error).__name__, original=repr(error))
        value = _finish(report, ERROR, str(error)[:200], {}, {}, executed=execute)
        _store(root, entry, phase, value)
        raise
    code = 0 if code is None else code if isinstance(code, int) else 1
    text = ''.join(tee.seen)
    result = _last_json(text)
    if result is None:
        status, counts = COMPLETE, {}
        if code:
            report.add_problem('运行', '脚本异常退出，没有返回结果', next_step or '看输出原文处理后重跑', original=text.strip()[-400:])
            status = BLOCKED
    else:
        if code and result.get('ok') is not False:
            result = {**result, 'ok': False}
        status, counts = build_report(report, result, execute)
        if next_step:
            for problem in report.problems:
                problem['next_step'] = next_step
    value = _finish(report, status, '退出码%d' % code, counts, _outputs(result or {}), executed=execute)
    if execute:
        _store(root, entry, phase, value)
    if report.problems:
        for line in format_lines(value):
            print(line, file=sys.stderr, flush=True)
    return code
