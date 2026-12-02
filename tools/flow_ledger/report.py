"""报告：报销单总表、费用明细总表、应收与成员往来（CSV＋Excel）、待处理与汇总。都写到流水处`报告/`，是派生物，不手改。"""
from __future__ import annotations

import sys
import tempfile
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from . import store
from .link import post_reimb_refunds
from .chain import CLAIM_COLUMNS, ITEM_COLUMNS, RECEIVABLE_COLUMNS
from .store import fmt_money, money, now, write_csv, write_text

STATE_ORDER = ['缺票', '待开票', '有票未建单', '已建草稿', '审批中', '退回待改', '审批完成待付款', '有单号未见学校状态',
               '原单已撤销', '已撤销', '学校已付款', '部分到账', '已到账', '已核减结清', '已报销（本地记录）', '历史查重']
WIDE = {'说明', '摘要', '本地报销单', '学校状态', '要处理', '流水核对', '收款分配', '到账情况', '本地案件', '备注'}
NUMERIC_COLS = {'未到账', '核减金额', '审核核减', '金额', '已到账', '申报额', '本地明细金额', '已申报或已交出应收', '未到账余额', '待建单或待开票',
                '涉本人垫付代收差额', '成员结清净转入'}


def _order(state: str) -> int:
    return STATE_ORDER.index(state) if state in STATE_ORDER else 99


def _xlsx(path: Path, sheet: str, headers: list[str], rows: list[dict], frozen=False):
    tools = Path(__file__).resolve().parents[1]
    if str(tools) not in sys.path:
        sys.path.insert(0, str(tools))
    from simple_xlsx import write_xlsx
    widths = [32 if h in WIDE else 14 for h in headers]
    numeric = {headers.index(h) for h in NUMERIC_COLS if h in headers}
    values = [[r.get(h, '') for h in headers] for r in rows]
    if not frozen:
        write_xlsx(path, sheet, headers, values, widths, numeric=numeric)
        return
    # ZIP entries normally carry wall-clock timestamps. Freeze the container as well as the report.
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        source = Path(folder) / 'source.xlsx'
        target = Path(folder) / 'report.xlsx'
        write_xlsx(source, sheet, headers, values, widths, numeric=numeric)
        with ZipFile(source) as original, ZipFile(target, 'w') as dest:
            for name in original.namelist():
                dest.writestr(ZipInfo(name), original.read(name), compress_type=ZIP_DEFLATED)
        target.replace(path)


def _table(lines: list[str], title: str, rows: list[dict], amount_key: str):
    by_state = defaultdict(lambda: [0, Decimal(0), 0])
    for r in rows:
        st = r['派生状态']
        by_state[st][0] += 1
        amt = money(r.get(amount_key))
        if amt is None:
            by_state[st][2] += 1
        else:
            by_state[st][1] += amt
    lines += ['', f'## {title}', '', '| 状态 | 笔数 | 金额（元） |', '|---|---:|---:|']
    out = {}
    for state in sorted(by_state, key=_order):
        n, amount, missing = by_state[state]
        amt_text = fmt_money(amount) + (f'（另有{missing}笔缺额）' if missing else '')
        lines.append(f'| {state} | {n} | {amt_text} |')
        out[state] = [n, fmt_money(amount), missing] if missing else [n, fmt_money(amount)]
    return out


def write_all(home: Path, items: list[dict], claims: list[dict], flows: list[dict], links: list[dict], extra: dict,
              label: str = '', *, deterministic_ts: str | None = None, as_of: str | None = None) -> dict:
    out = store.safe_child_path(home / '报告', label, label='报告名称') if label else home / '报告'
    items = sorted(items, key=lambda r: (_order(r['派生状态']), r.get('付款日期', '')))
    claims = sorted(claims, key=lambda r: (_order(r['派生状态']), r.get('申请日期', '')))
    receivables = extra.get('receivables') or []
    write_csv(out / '费用明细总表.csv', ITEM_COLUMNS, items)
    write_csv(out / '报销单总表.csv', CLAIM_COLUMNS, claims)
    _xlsx(out / '费用明细总表.xlsx', '费用明细', ITEM_COLUMNS, items, frozen=bool(deterministic_ts or as_of))
    _xlsx(out / '报销单总表.xlsx', '报销单', CLAIM_COLUMNS, claims, frozen=bool(deterministic_ts or as_of))
    outputs = [str(out / n) for n in ('报销单总表.xlsx', '费用明细总表.xlsx', '待处理与汇总.md')]
    write_csv(out / '应收与成员往来.csv', RECEIVABLE_COLUMNS, receivables)
    _xlsx(out / '应收与成员往来.xlsx', '应收与成员往来', RECEIVABLE_COLUMNS, receivables, frozen=bool(deterministic_ts or as_of))
    outputs.append(str(out / '应收与成员往来.xlsx'))

    lines = [f'# 报销全链报告{"（" + label + "）" if label else ""}', '',
             f'生成：{deterministic_ts or as_of or now()}。派生物，改正本或导入新账单后重新`refresh`。', '']
    claim_states = _table(lines, '报销单按状态', claims, '申报额')
    item_states = _table(lines, '费用明细按状态', items, '金额')

    if receivables:
        lines += ['', '## 报销应收与成员往来', '',
                  '| 人员 | 币种 | 已申报应收 | 已到账 | 审核核减 | 未到账余额 | 待建单/待开票 | 涉本人垫付代收差额 | 成员结清净转入 |',
                  '|---|---|---:|---:|---:|---:|---:|---:|---:|']
        for r in receivables:
            lines.append(f'| {r["人员"]} | {r.get("币种") or "CNY"} | {r["已申报或已交出应收"]} | {r["已到账"]} | {r.get("审核核减") or "0.00"} | {r["未到账余额"]} | '
                         f'{r["待建单或待开票"]} | {r["涉本人垫付代收差额"] or "—"} | {r["成员结清净转入"] or "—"} |')

    todo_claims = [c for c in claims if c['要处理']]
    todo_items = [i for i in items if i['要处理']]
    lines += ['', f'## 报销单要处理（{len(todo_claims)}）', '']
    lines += [f'- {c["学校单号"] or c["本地报销单"]}｜{c["摘要"]}｜{c["申报额"]}元｜{c["派生状态"]}：{c["要处理"]}'
              for c in todo_claims] or ['无']
    lines += ['', f'## 明细差额（报销单金额和本地明细合计不一致，{sum(1 for c in claims if c["明细差额"])}）', '']
    lines += [f'- {c["学校单号"]}｜{c["摘要"]}｜单据{c["申报额"]}，明细{c["本地明细金额"]}，差{c["明细差额"]}'
              for c in claims if c['明细差额']] or ['无']
    lines += ['', f'## 费用要处理（{len(todo_items)}）', '']
    lines += [f'- {i["编号"]}｜{i["说明"]}｜{i["金额"]}元｜{i["学校单号"]}｜{i["派生状态"]}：{i["要处理"]}'
              for i in todo_items] or ['无']
    linked = {l['flow_id'] for l in links}
    personal_ids = {f.get('flow_id') for f in flows if f.get('classification') == '个人'}
    missing = [f for f in flows if f.get('flow_id') not in personal_ids and f.get('classification') in extra.get('report_classes', [])
               and f.get('direction') == '支出' and not f.get('dup_of') and f['flow_id'] not in linked]
    lines += ['', f'## 流水里疑似要报、台账没登记（{len(missing)}）', '']
    lines += [f'- {f["occurred_at"][:10]} {f["channel"]} {f.get("merchant_norm") or f["counterparty"]} {f["description"]} {f["amount"]}元'
              f'（{f["classification"]}/{f.get("spend_category", "")}，{f["flow_id"]}）'
              for f in sorted(missing, key=lambda f: f['occurred_at'])] or ['无']
    unmatched = extra.get('unmatched_payments', [])
    lines += ['', f'## 台账有付款、已导入账单里没找到（{len(unmatched)}）', '']
    lines += [f'- {p["payment_id"]} {p["date"]} {p["amount"]}元 {p["payee"]}' for p in unmatched] or ['无']
    queue = [q for q in extra.get('queue', []) if q.get('flow_id') not in personal_ids]
    refund_types = {'已报后退款', '退款与申报先后待核'}
    refunds = extra.get('post_reimb_refunds')
    if refunds is None:
        refunds = post_reimb_refunds(flows, links, items, claims)
    issues = {r.get('flow_id'): r for r in extra.get('queue', []) if r.get('problem') in refund_types}
    issues.update({r['flow_id']: r for r in refunds})
    lines += ['', f'## 已报后退款与先后待核（{len(issues)}）', '']
    for fid, issue in sorted(issues.items()):
        serials = '、'.join(issue.get('serials') or []) or issue.get('serial_no') or '待核'
        lines.append(f'- {issue.get("issue_id") or fid}｜{issue["problem"]}｜原付款 {issue.get("refund_of") or "待核"}'
                     f'｜退款流水 {fid}｜报销单 {serials}｜{issue.get("next_action") or "核对原付款、申报日期及退款凭证"}')
    if not issues:
        lines.append('无')
    queue = [q for q in queue if q.get('problem') not in refund_types]
    lines += ['', f'## 归并待核（{len(queue)}）', '']
    lines += [f'- {q["flow_id"]}：{q["problem"]} {q.get("targets", "")}' for q in queue] or ['无']
    months = defaultdict(set)
    for f in flows:
        if f.get('flow_id') not in personal_ids:
            months[f.get('account_id') or '（未识别）'].add((f.get('occurred_at') or '')[:7])
    lines += ['', '## 报销与其他流水的观测月份', '', '| 账户 | 已导入的月份 |', '|---|---|']
    lines += [f'| {acc} | {"、".join(sorted(ms))} |' for acc, ms in sorted(months.items())] or ['| — | 还没有导入账单 |']
    if flows:
        lines += ['', '## 流水财务分类', '', '| 分类 | 条数 |', '|---|---:|']
        lines += [f'| {k} | {v} |' for k, v in Counter(f.get('classification', '') for f in flows).most_common()]
    write_text(out / '待处理与汇总.md', '\n'.join(lines) + '\n')
    return {'claims': len(claims), 'items': len(items), 'claims_by_state': claim_states, 'items_by_state': item_states,
            'todo': {'claims': len(todo_claims), 'items': len(todo_items)}, 'missing_registration': len(missing),
            'receivables': len(receivables), 'outputs': outputs}
