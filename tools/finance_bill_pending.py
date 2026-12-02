"""挂单信息的归类与抄录：按学校状态筛选归类，读理由、联系人和审批完成时间。"""
from __future__ import annotations

import json
from pathlib import Path
import re

from finance_bill_export import money_text
from finance_page_session import PageError

HERE = Path(__file__).resolve().parent
# 学校列表的官方状态筛选值；账号没有的选项由页面侧标记跳过。
PENDING_FILTERS = {'BX_LCYGQ': '流程已挂起', 'BX_YBFJ': '缺少附件退回补录', 'BX_DBCCL': '待补充材料', 'BX_YBXTH': '问题单'}
SCOPES = {'self': ['USER'], 'project': ['PROJ'], 'all': ['USER', 'PROJ'], '本人': ['USER'], '项目': ['PROJ'], '全部': ['USER', 'PROJ']}
SCOPE_LABEL = {'USER': '本人', 'PROJ': '负责项目'}


def contract(name):
    # 仓库里在data目录；部署时和工具放在同一目录。
    path = HERE / name if (HERE / name).is_file() else HERE.parent / 'data' / name
    return json.loads(path.read_text(encoding='utf-8'))


def pending_reason(row):
    opinion = (row.get('t.process_opinion') or '').strip()
    if opinion:
        return opinion
    detail = (row.get('t.status_name_dtl') or '').strip()
    match = re.search(r'【(.*)】', detail, re.S)
    return (match.group(1) if match else detail).strip()


def clean_multi(value):
    # 学校列表里多值字段用<br />分隔。
    return re.sub(r'\s*<br\s*/?>\s*', '、', str(value or '')).strip('、 ')


def read_contact(page, uid, row):
    """备注里写着“挂单请联系 某某”，处理挂单时最需要；只读本人名下单据。返回(文本, 错误)。"""
    try:
        value = page.call('reimbursementBusinessApi', {'action': 'bill-read', 'domain': 'basic', 'case_id': 'bill-batch', 'expected_userid': uid,
                          'serial': row['t.serial_no'], 'expected_amount': money_text(row['t.total_amt']),
                          'contracts': contract('finance_business_contracts.json')['domains']['basic']}, 30)
    except PageError as error:
        if error.identity_changed:
            raise
        return '', str(error)
    for section in value.get('sections') or []:
        for item in section.get('rows') or []:
            for key, text in item.items():
                if key.upper().endswith('CL_ABST') and text:
                    return str(text).strip(), None
    return '', None


def latest_log(entries):
    useful = [e for e in entries if (e.get('t.op_comment') or '').strip() or (e.get('t.op_date') or '').strip()]
    if not useful:
        return {}
    return max(useful, key=lambda e: e.get('t.op_date') or '')


def collect_pending(results):
    """按学校官方状态筛选归类；不在筛选里但意见写明“挂起”的未结单也收进来，避免漏。"""
    found, order = {}, []
    for result in results:
        for row in result['rows']:
            serial = row['t.serial_no']
            kind = PENDING_FILTERS.get(result['status'])
            if not kind:
                text = (row.get('t.process_opinion') or '') + (row.get('t.status_name_dtl') or '')
                if '挂起' not in text or row.get('t.status') == '30':
                    continue
                kind = '意见含挂起'
            if serial not in found:
                found[serial] = {'row': row, 'kinds': [], 'scopes': []}
                order.append(serial)
            item = found[serial]
            if kind not in item['kinds'] and not (kind == '意见含挂起' and item['kinds']):
                item['kinds'].append(kind)
            if SCOPE_LABEL[result['scope']] not in item['scopes']:
                item['scopes'].append(SCOPE_LABEL[result['scope']])
    return [found[s] for s in sorted(order, key=lambda s: (found[s]['row'].get('t.req_date', ''), s))]
