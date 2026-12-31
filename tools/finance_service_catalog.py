"""固定财务业务目录与只读路由；复用已有入口，不执行、授权或探测业务。"""

import re
from pathlib import Path

from assistant_contract import APIError, SERVICE_PURPOSES


KEYWORDS = {
    'activity': ('活动经费', '活动预算', '团学审批', '审批表'),
    'materials': ('发票', '票据', '付款材料', '支付凭证', '分单', '材料整理'),
    'daily': ('日常报销', '学生活动报销', '普通报销'),
    'domestic_travel': ('国内差旅', '出差', '交通住宿', '差旅补助'),
    'remuneration': ('学生劳务', '劳务', '学生薪酬'),
    'correction': ('退回', '续办', '补件', '误单', '撤单', '超时', '恢复'),
    'delivery': ('导出', '打印', '挂单', '报销流转', '投递', '交付', 'pdf'),
    'procurement': ('采购', '智采', '资产', '入库'),
    'activity_budget': ('预算审批衔接', '预算结果'),
    'overseas_travel': ('国际差旅', '境外差旅', '出国', '外事'),
    'legacy_reimbursement': ('不等候', '不等侯', '旧报账'),
    'loans_transfers': ('借款', '还款', '校内转账'),
    'other_remuneration': ('其他薪酬', '专家咨询', '非学生薪酬'),
}


# 标题与《报销操作速查》一致，命令行和助手共用同一份办理步骤。
DRAFT_ATTACHMENTS = '补付款凭证、订单或其他附件'
APPROVED_ATTACHMENTS = '审批完成后补录附件'
ACTION_TOPICS = {
    '合单或增减已建单的发票': ('合单', '并单', '两单合一', '合并报销单', '合并一张', '合成一张', '合成一个单', '追加发票', '增减发票', '草稿加票', '已建单加票'),
    '撤销报销单': ('撤销报销单', '撤销草稿', '撤销原单', '撤单', '撤旧单'),
    '改摘要或报销袋名称': ('改摘要', '改名称', '改标题', '改抬头', '报销袋命名', '报销单命名'),
    '改收款人或分配金额': ('改收款人', '改打款人', '改转卡', '调整收款金额'),
    '改经费或费用科目': ('改科目', '改经费', '改分类', '换经费'),
    DRAFT_ATTACHMENTS: ('补附件', '传附件', '补付款凭证', '补支付凭证', '补证明材料'),
    '核对财务挂单与补件要求': ('挂单原因', '挂单原文', '挂单意见', '挂单备注', '挂单要求', '挂单补件', '退回原因', '财务反馈', '补件要求', '报销流转'),
    APPROVED_ATTACHMENTS: ('挂单补附件', '挂单补传', '附件补录', '补录附件', '缺少附件退回', '退回补附件'),
    '退回草稿或508节点修改': ('退回草稿', '撤回草稿', '撤回修改', '508撤回', '508退回', '本人拒绝', '508拒绝'),
}


def action_guides(query):
    titles = [title for title, aliases in ACTION_TOPICS.items() if any(word in query for word in aliases)]
    # 审批完成后的附件补录和草稿的“补附件”是两个入口，避免短词误导。
    after_approval = APPROVED_ATTACHMENTS in titles or any(word in query for word in ('挂单', '审批完成', '已审批'))
    if DRAFT_ATTACHMENTS in titles and after_approval:
        titles.remove(DRAFT_ATTACHMENTS)
        if APPROVED_ATTACHMENTS not in titles:
            titles.append(APPROVED_ATTACHMENTS)
    if not titles:
        return []
    path = Path(__file__).resolve().parents[1] / 'docs' / '报销操作速查.md'
    sections = {}
    for entry in path.read_text(encoding='utf-8').split('\n## ')[1:]:
        title, _, body = entry.partition('\n')
        sections[title] = body.strip()
    return [{'title': title, 'instructions': sections[title]} for title in titles]


def _validate_request(service, query, service_id, case_id, purpose):
    if not isinstance(query, str) or len(query) > 120:
        raise APIError('invalid_service_query', 'query须为不超过120字的业务关键词')
    if not isinstance(purpose, str) or purpose not in SERVICE_PURPOSES:
        raise APIError('unknown_service_purpose', 'purpose须为'+'、'.join(SERVICE_PURPOSES))
    if service_id is not None and (not isinstance(service_id, str) or service_id not in KEYWORDS):
        raise APIError('unknown_service', 'service_id须从业务目录选择')
    if case_id is not None:
        service.case_id(case_id)


def _matching_services(terms, service_id, context):
    """每个查询词都要匹配同一项业务。候选保留本次目的和案件。"""
    data = catalog()
    matches = []
    for kind in ('services', 'extensions'):
        for row in data[kind]:
            key = row['id']
            if service_id is not None and key != service_id:
                continue
            words = [word.casefold() for word in (key, row['title'], *KEYWORDS[key])]
            if not all(any(term in word or word in term for word in words) for term in terms):
                continue
            action = {'tool': 'reimbursement_services', 'arguments': dict(context, service_id=key)}
            matches.append(dict(row, kind=kind, select_action=action))
    return matches


def _submitted_orders(service, case_id):
    """没有本地回执时继续显示业务指南。有效单号由原案件总览判定。"""
    if case_id is None:
        return None
    _, paths = service.resolve(case_id)
    receipts = paths['case'].parent / 'legacy-submissions'
    if any(receipts.glob('*.json')):
        return service.overview(case_id)['legacy_submitted_orders']
    return None


def route(service, query='', service_id=None, case_id=None, purpose='query'):
    """返回操作说明或下一入口。办理进度和授权由案件总览核对。"""
    _validate_request(service, query, service_id, case_id, purpose)
    terms = re.findall(r'[^\s,，、;；]+', query.casefold())
    context = {'purpose': purpose}
    if case_id is not None:
        context['case_id'] = case_id
    case_only = case_id is not None and not terms and service_id is None
    matches = [] if case_only else _matching_services(terms, service_id, context)

    def finish(status, tool, arguments, reason, needed=(), **extra):
        return {
            'ok': True, 'schema': 'ustc-finance-service-route-v1', 'query': query.strip(),
            **context, 'matches': matches, 'system_write': False, 'browser_access': False,
            'financial_action_started': False, 'needed_inputs': list(needed), 'status': status,
            'next_action': {'tool': tool, 'arguments': arguments, 'reason': reason},
            **extra,
        }

    def overview():
        service.resolve(case_id)
        return finish('ready_for_overview', 'reimbursement_overview', {'case_id': case_id},
                      '先读本案现有进度、原任务和待核回执；后续完全沿overview，不在入口重复派发业务')

    if query and service_id is None:
        cards = action_guides(query)
        if cards:
            return finish('action_guide', 'reimbursement_guide', {'topic': 'actions'},
                          '已返回命中操作的系统位置、办理步骤和完成标志', action_guides=cards)

    if case_only:
        return overview()

    if not matches:
        return finish('no_match', 'reimbursement_services', {},
                      '未匹配业务，先列出目录再选择；不会猜测新业务', ('query_or_service_id',))
    if len(matches) > 1:
        return finish('needs_selection', 'reimbursement_services', context,
                      '请选择候选中的select_action，不默认使用第一项', ('service_id',))
    row = matches[0]
    if row['id'] == 'legacy_reimbursement':
        orders = _submitted_orders(service, case_id)
        if orders is not None:
            return finish('ready_for_overview', 'reimbursement_overview', {'case_id': case_id},
                          '本案已有不等候正式单回执，沿原编号查询或导出',
                          submitted_orders=orders, orders_are_cached=True)
        return finish('partial_native', 'reimbursement_guide', {'topic': 'services'}, row['coverage'])
    if row['kind'] == 'extensions':
        return finish('needs_adapter', 'reimbursement_guide', {'topic': 'services'}, row['next_step'])
    if row['id'] == 'procurement':
        return finish('needs_adapter', 'reimbursement_guide', {'topic': 'services'}, row['limits'])

    if case_id is not None:
        return overview()
    if row['id'] == 'materials' and purpose in {'query', 'prepare'}:
        return finish('ready_for_materials', 'reimbursement_capabilities', {'intent': 'materials'},
                      '从原材料收件与分单入口取得本次所需资料和专项，不新建财务单')
    if row['id'] == 'activity' and purpose == 'query':
        return finish('ready_for_guide', 'reimbursement_guide', {'topic': 'activity'},
                      '先查看审批表所需字段与材料；表格生成沿本案原工具')
    return finish('needs_case', 'reimbursement_cases', {},
                  '先从已登记案件选择case_id，再以同一业务和目的返回本入口；不自动新建或沿用旧案', ('case_id',))


def catalog():
    def service(key, title, guide, coverage, limits):
        return {'id': key, 'title': title, 'coverage': coverage, 'limits': limits,
                'next_action': {'tool': 'reimbursement_guide', 'arguments': {'topic': guide}},
                'system_write': False}

    return {
        'schema': 'ustc-finance-services-v1',
        'scope': '导航覆盖不等于在线办理能力；真实验收以各动作、设备和本案回执为准',
        'system_write': False,
        'services': [
            service('activity', '活动经费与审批材料', 'activity',
                    '现有团学审批表检查及本地草稿生成',
                    '预算和本次经费须有来源；草稿不代表经费获批或线上审批完成'),
            service('materials', '票据、付款材料与分单', 'intake',
                    '原件归档、逐票核对、已有付款材料关联及分单规划',
                    '规范先按本案明确身份和用途选择，不继承旧案经费或授权'),
            service('daily', '日常与学生活动报销', 'business',
                    '固定HTTP选票、建单、基本信息、经费、支付及流程适配',
                    '只支持已登记动作；本人确认、后续角色审批、付款分别核实'),
            service('domestic_travel', '国内差旅与同单补助', 'business',
                    '有票国内差旅同单补助、人员行程读取及已有固定适配',
                    '不默认拆补助单；行程编辑及不同设备写入范围按原接口记录核对'),
            service('remuneration', '学生劳务与薪酬', 'remuneration',
                    '学生一般薪酬的固定HTTP及来源绑定流程',
                    '不等于其他薪酬类别、专家咨询费或全部支付路线已适配'),
            service('correction', '退回续办与误单处理', 'business',
                    '本人日常拒绝退回(-3/578)与未审508原单撤回修改、申请人508拒绝、明确授权的未提交草稿撤销及原任务恢复',
                    '保留原单和材料证据；未知结果不重放，已进入后续审批节点的单据不撤回'),
            service('delivery', '正式导出、挂单与交付', 'bills',
                    '正式财务PDF批量导出、挂单清单、查看报销流转的财务原备注及材料交付',
                    '导出、打印、投递、审核和到账是不同状态'),
            service('legacy_reimbursement', '不等候报账', 'services',
                    'Mac国际差旅支持建单、同单补费、单人或多人校内转卡、单项目经费、按号查单及导出学校打印PDF',
                    '提交结果以订单列表按号核对为准；转卡结算信息不代表已付款'),
            service('procurement', '小额零星采购与资产衔接', 'services',
                    '2026年11月智采试运行的官方路线与适用范围导航',
                    '采购、冻结经费、验收和资产入库尚无本工具自动写入适配'),
        ],
        'extensions': [
            {'id': 'activity_budget', 'title': '活动预算与审批结果衔接',
             'status': 'needs_adapter', 'next_step': '先确定预算来源、主管部门、审批表及结果读取合同'},
            {'id': 'overseas_travel', 'title': '国际差旅与外事材料',
             'status': 'needs_adapter', 'next_step': '核对当前官方系统及本案外事、行程和币种材料，不套用国内差旅写入'},
            {'id': 'loans_transfers', 'title': '借款、还款与校内转账',
             'status': 'needs_adapter', 'next_step': '先读当前业务指南和原生定义，再新增固定参数、授权及独立回读适配'},
            {'id': 'other_remuneration', 'title': '其他薪酬与专家咨询费',
             'status': 'needs_adapter', 'next_step': '按人员类别、期间、税务和支付路线单独适配，不复用学生薪酬结论'},
        ],
    }
