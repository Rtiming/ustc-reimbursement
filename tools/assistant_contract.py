"""公共接口目录与枚举的唯一正本；只描述固定入口，不持有业务状态。"""

from __future__ import annotations

CASE_PROFILES = ('student_activity', 'research_purchase', 'travel')
CAPABILITY_INTENTS = ('flow', 'materials', 'review', 'rules', 'ocr', 'finance', 'export', 'business')
SERVICE_PURPOSES = ('query', 'prepare', 'resume', 'deliver')
MATERIAL_OPERATIONS = frozenset({'material_intake', 'material_ocr'})
REGISTERED_PHASES = (
    'status',
    'fill',
    'ready',
    'prepare-submit',
    'materials',
    'approve',
    'export-system',
    'print',
    'export-list',
    'finish',
)
WORKFLOW_PHASES = (
    'status',
    'run',
    'deliver',
    'all',
    'submit',
    'prepare-submit',
    'ready',
    'fill',
    'materials',
    'approve',
    'export-system',
    'print',
    'export-list',
    'finish',
)
DOCS = {
    'flow': 'docs/个人消费与报销体系操作手册.md',
    'review': 'docs/材料核对工作台.md',
    'quickstart': 'docs/助手快速开始.md',
    'start': 'docs/助手接口使用.md',
    'workflow': 'docs/助手操作规程.md',
    'fields': 'docs/参数与字段目录.md',
    'materials': 'docs/报销规范与材料规则.md',
    'printing': 'docs/材料整理与单面打印.md',
    'activity': 'templates/activity_approval/README.md',
    'devices': 'docs/换设备与首次运行.md',
    'ledger': 'docs/报销总账与数据格式.md',
    'standards': 'skills/ustc-reimbursement/references/standards-system.md',
    'intake': 'docs/材料归档与归一化入口.md',
    'planning': 'docs/规范维护与批次规划.md',
    'export': 'docs/财务PDF导出.md',
    'bills': 'docs/批量导出与挂单清单.md',
    'windows': 'docs/Windows静默财务桥.md',
    'ocr': 'docs/OCR统一流程.md',
    'remuneration': 'skills/ustc-reimbursement/references/remuneration.md',
    'execution': 'skills/ustc-reimbursement/references/execution-modes.md',
    'business': 'docs/底层业务接口.md',
    'services': 'docs/财务业务导航.md',
    'actions': 'docs/报销操作速查.md',
}
FLOW_METHODS = ('flow_query', 'flow_search', 'flow_trace', 'flow_overview', 'flow_index_query')
FLOW_SECTIONS = ('summary', 'status', 'audit', 'coverage', 'insights', 'school_inflows',
                 'ai_reconcile', 'parsers', 'reclassify')
FLOW_INDEX_ACTIONS = ('search', 'graph', 'evidence_audit')
GUIDE_LANGUAGES = ('zh', 'en')
DOCS.update({'batch-workflow': 'docs/整批流程与登记.md', 'configuration': 'docs/配置说明.md', 'security': 'distribution/SECURITY.md'})
DOCS_EN = {'quickstart': 'docs/en/user-guide.md', 'start': 'docs/en/user-guide.md', 'workflow': 'docs/en/batch-workflow.md', 'batch-workflow': 'docs/en/batch-workflow.md', 'fields': 'docs/en/interfaces.md', 'devices': 'docs/en/deployment.md', 'configuration': 'docs/en/configuration.md', 'security': 'distribution/SECURITY.en.md', 'standards': 'docs/en/rules-and-planning.md', 'planning': 'docs/en/rules-and-planning.md', 'materials': 'docs/en/materials-and-ocr.md', 'printing': 'docs/en/materials-and-ocr.md', 'activity': 'docs/en/materials-and-ocr.md', 'ledger': 'docs/en/materials-and-ocr.md', 'intake': 'docs/en/materials-and-ocr.md', 'ocr': 'docs/en/materials-and-ocr.md', 'export': 'docs/en/batch-workflow.md', 'windows': 'docs/en/batch-workflow.md'}
for topic in DOCS:
    DOCS_EN.setdefault(topic, 'docs/en/interfaces.md')
JSON_METHODS = frozenset(
    {
        *FLOW_METHODS,
        'cases',
        'categories',
        'contracts',
        'applicant_batch',
        'overview',
        'guide',
        'new_case',
        'update_case',
        'set_explanation',
        'verify_invoice',
        'search_spreadsheets',
        'read_taxi_itineraries',
        'audit_invoice_fields',
        'record_invoice_verification',
        'invoice_verification',
        'invoice_sources',
        'invoice_selection',
        'invoice_retry',
        'invoice_edit',
        'ledger_query',
        'ledger_trace',
        'check',
        'enqueue',
        'result',
        'capabilities',
        'services',
        'bridge',
        'register_workflow',
        'workflow',
        'material_review',
        'standards_init',
        'standards_add_profile',
        'standards_read',
        'standards_import',
        'standards_change',
        'standards_select',
        'batch_plan',
        'prepare_batch',
        'prepare_batch_file',
        'material_intake',
        'ocr_status',
        'material_ocr',
        'material_ocr_resume',
        'pdf_export',
        'print_batch',
        'bill_batch',
        'business',
        'finance_feedback',
        'intake_review',
        'task_view',
        'assist',
        'case_details',
        'case_journey',
        'case_finance',
        'case_delivery',
        'case_materials',
        'finance_connection',
        'material_requirements',
        'intake_groups',
        'receive_materials',
        'approver_batch',
        'pdf_export_inspect',
    }
)
# 这些MCP入口通过已有任务层执行；不能按名称猜成JSON直调方法。
MCP_JOB_OPERATIONS = (
    'scan',
    'tabs',
    'access',
    'expense_amount',
    'stage',
    'invoice',
    'correction',
    'submission',
    'read_system',
    'record_result',
    'activity',
    'render',
)


class APIError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


class GuidanceError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def validate_flow(method, params):
    """校验原始JSON值，避免传输层忽略未知字段、隐式转换数字或布尔值。"""
    from datetime import date
    from decimal import Decimal
    from inspect import signature
    import re
    from flow_ledger import db
    from flow_ledger.store import money

    if not isinstance(params, dict):
        raise APIError('invalid_params', 'params须为对象')
    parameters = signature(method)
    parameters.bind(**params)
    for key, value in params.items():
        if value is None and parameters.parameters[key].default is None:
            continue
        if key in ('limit', 'max_hops'):
            low, high = (1, 5000) if key == 'limit' else (0, 20)
            valid = type(value) is int and low <= value <= high
        elif key in ('items', 'include_duplicates'):
            valid = type(value) is bool
        elif key in ('min_amount', 'max_amount'):
            amount = money(value)
            valid = type(value) in (int, float, str) and amount is not None and abs(amount) <= Decimal((1 << 63) - 1) / 100 and amount == amount.quantize(Decimal('0.01'))
        else:
            valid = isinstance(value, str) and len(value) <= 4096 and chr(0) not in value
        if not valid:
            raise APIError('invalid_params', '无效参数 ' + key)
        if key in ('date_from', 'date_to', 'as_of') and date.fromisoformat(value).isoformat() != value:
            raise APIError('invalid_date', '日期须为YYYY-MM-DD')
        if key == 'year' and not re.fullmatch(r'[0-9]{4}', value):
            raise APIError('invalid_year', '年份须为YYYY')
        if key == 'month' and not re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', value):
            raise APIError('invalid_month', '月份须为YYYY-MM')
        choices = {'view': db.QUERYABLE, 'section': FLOW_SECTIONS, 'action': FLOW_INDEX_ACTIONS}.get(key)
        if choices and value not in choices:
            raise APIError('invalid_params', key + '须为' + '、'.join(choices))
    if method.__name__ == 'flow_trace' and not params['key'].strip():
        raise APIError('invalid_key', '需要编号')
    if params.get('action') == 'graph' and not (params.get('ref') or '').strip():
        raise APIError('invalid_ref', '关系图需要编号')
    if all(params.get(k) is not None for k in ('min_amount', 'max_amount')):
        if money(params['min_amount']) > money(params['max_amount']):
            raise APIError('invalid_amount', '金额下限超过上限')


def dispatch_request(service, request):
    """CLI只派发既有明确方法；不开放对象属性、任意函数或任意脚本。"""
    if not isinstance(request, dict) or request.get('method') not in JSON_METHODS:
        raise APIError('unknown_method', 'method不在固定接口目录')
    method = getattr(service, request['method'])
    params = request.get('params', {})
    if request['method'] in FLOW_METHODS:
        from flow_ledger.store import FlowError
        validate_flow(method, params)
        try:
            return method(**params)
        except FlowError as exc:
            raise APIError('flow_read_failed', str(exc)) from exc
    return method(**params)


def json_routes():
    routes = {
        'reimbursement_' + method: {'method': method}
        for method in sorted(JSON_METHODS - {'enqueue', 'contracts'})
    }
    routes.update(
        {
            'reimbursement_' + operation: {'method': 'enqueue', 'operation': operation}
            for operation in MCP_JOB_OPERATIONS
        }
    )
    return routes


def tool_catalog(tools, sdk_version):
    """目录由真实MCP schema产生，同时验证每项都有明确JSON路径。"""
    rows = [tool.model_dump(by_alias=True, exclude_none=True) for tool in tools]
    names = [row['name'] for row in rows]
    routes = json_routes()
    if len(set(names)) != len(names) or set(names) != set(routes):
        raise APIError('interface_catalog_drift', '实际MCP工具与公共接口目录不同，须同步同一合同')
    return {'api_version': 1, 'mcp_sdk': sdk_version, 'tools': rows, 'json_routes': routes}
