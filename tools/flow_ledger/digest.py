"""按原消费月份归集已关联退款，生成适合分享前复核的月报。"""
from __future__ import annotations

import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from . import crosscheck
from .insights import _personal, currency_of, cutoff_date, snapshot_flows
from .reconcile_audit import ZERO, month_index, month_name, run_full_audit
from .store import fmt_money, money, write_text


def _label(value):
    # 商户字段可能带账号或换行；正文、备注和聊天命中一律不进入月报。
    value = re.sub(r'\d(?:[\s-]*\d){5,}', lambda m: '…' + re.sub(r'\D', '', m[0])[-4:], value)
    return re.sub(r'[\r\n\t|<>*`\[\]]', ' ', value)[:50].strip() or '未知'


def _spending(flows):
    totals = defaultdict(Decimal)
    categories, merchants = defaultdict(lambda: defaultdict(Decimal)), defaultdict(lambda: defaultdict(Decimal))
    latest = ''
    for when, merchant, category, net, _ in _personal(flows):
        stamp = when.isoformat()
        latest = max(stamp, latest)
        month = stamp[:7]
        totals[month] += net
        categories[month][_label(category)] += net
        merchants[month][_label(merchant)] += net
    return latest, totals, categories, merchants


def _change(current, baseline):
    if baseline is None or baseline == 0:
        return None
    return fmt_money((current - baseline) * 100 / baseline)


def _queue(state, closure):
    queue = {name: {'count': 0, 'amount': ZERO, 'unknown_amounts': 0} for name in ('未到账', '学校待付款', '待建单', '待开票')}
    def add(label, amount):
        group = queue[label]
        group['count'] += 1
        if amount is None:
            group['unknown_amounts'] += 1
        else:
            group['amount'] += amount
    for row in closure['bank_closure']['exceptions']:
        if row.get('amount_closed'):
            continue
        diff = money(row['difference'])
        if row['bank_evidence_verified'] and diff is not None and diff <= ZERO:
            continue
        add('未到账', max(diff, ZERO) if diff is not None and (row['bank_evidence_verified'] or not money(row['received'])) else None)
    for claim in state.get('claims', []):
        if claim.get('派生状态') == '审批完成待付款':
            add('学校待付款', money(claim.get('申报额')))
    for it in state.get('items', []):
        status = it.get('派生状态')
        if status == '有票未建单':
            add('待建单', money(it.get('金额')))
        elif status in ('缺票', '待开票'):
            add('待开票', money(it.get('金额')))
    for group in queue.values():
        group['amount'] = fmt_money(group['amount'])
    return queue


def build_monthly_digest(home: Path, state: dict, config: dict, *, month: str = '', audit_report: dict | None = None,
                         audit: dict | None = None, as_of: str | None = None, generation_id: str | None = None) -> dict:
    audit = audit if audit is not None else audit_report
    cutoff = cutoff_date(as_of or state.get('as_of') or (audit or {}).get('as_of'))
    if audit is not None and audit.get('as_of', cutoff) != cutoff:
        raise ValueError('快照与审计截点不同')
    flows = snapshot_flows(state.get('flows', []), cutoff)
    if audit is None:
        audit = run_full_audit(home, state, config, as_of=cutoff)
    state = dict(state, flows=flows)
    generation_id = generation_id or state.get('generation_id') or audit.get('generation_id', '')
    if audit.get('generation_id') and audit['generation_id'] != generation_id:
        raise ValueError('快照与审计代次不同')
    all_flows = flows
    flows = [f for f in all_flows if currency_of(f) == 'CNY']
    latest, totals, categories, merchants = _spending(flows)
    if not month:
        stamp = latest or cutoff
        month = month_name(month_index(stamp[:7]) - int(int(stamp[8:10]) < 7))
    index = month_index(month)
    net = totals.get(month, ZERO)
    mom = _change(net, totals.get(month_name(index - 1)))
    yoy = _change(net, totals.get(month_name(index - 12)))
    def top(groups):
        return [{'name': key, 'net': fmt_money(value)}
                for key, value in sorted(groups[month].items(), key=lambda p: (-p[1], p[0]))[:5]]
    by_currency = {}
    currencies = sorted(set(audit['cashflow_by_currency']) | {currency_of(f) for f in all_flows} | {'CNY'},
                        key=lambda c: (c != 'CNY', c))
    for currency in currencies:
        months = audit['cashflow_by_currency'].get(currency, [])
        row = next((r for r in months if r['month'] == month), {})
        if currency == 'CNY':
            p_net = net
        else:
            _, c_totals, _, _ = _spending([f for f in all_flows if currency_of(f) == currency])
            p_net = c_totals.get(month, ZERO)
        by_currency[currency] = {
            'personal_net': fmt_money(p_net),
            'cashflow_net': fmt_money(Decimal(row.get('net_cents', 0)) / 100),
        }
    queue = _queue(state, audit['reimbursement_closure'])
    available = all(k in state for k in ('view', 'school_rows', 'settlements', 'claims', 'links')) and all(
        k in state['view'] for k in ('payments', 'ai_expenses', 'draft_expenses'))
    findings = crosscheck.run(state, config)['findings'] if available else []
    candidates = [{'flow_id': f['flow_id'], 'date': f['date'], 'net': f['net_amount']} for f in findings
                  if f['date'].startswith(month) and f['priority'].startswith('P1')][:5]
    actions = [rec['action'] + f"（{rec['count']}项）" for rec in audit['recommendations']]
    if candidates:
        actions.insert(0, '复核本月高置信漏报候选的付款凭证与经费归属')
    if len(actions) < 3:
        actions.extend(['复核本月账单导出的起止日期', '抽查净消费与已关联退款', '留存本月原件及导入回执'][:3-len(actions)])
    data = {'month': month, 'personal_net': fmt_money(net), 'mom_pct': mom, 'yoy_pct': yoy,
            'top_categories': top(categories), 'top_merchants': top(merchants), 'cashflow_net': by_currency['CNY']['cashflow_net'],
            'by_currency': by_currency, 'settlement_by_currency': audit['settlement_by_currency'], 'aging': audit['aging'], 'as_of': cutoff, 'generation_id': generation_id,
            'closure_counts': audit['reimbursement_closure']['counts'],
            'queue': queue, 'high_confidence': candidates, 'crosscheck_available': available,
            'health_score': audit['health_score'], 'recommendations': actions[:5]}
    def pct(value):
        return value + '%' if value is not None else '无可比基数'
    lines = [f'# {month}财务与报销简报', '', f'快照 {generation_id or "未登记"} · 截至 {cutoff}', '',
             f"个人净消费{data['personal_net']}元，环比{pct(mom)}，同比{pct(yoy)}。现金流净结余{data['cashflow_net']}元。",
             f"当前账本健康评分{audit['health_score']}/100。", '']
    for currency, row in by_currency.items():
        if currency != 'CNY':
            lines.append(f"- {currency} 个人净消费 {row['personal_net']}，现金流净结余 {row['cashflow_net']}")
    for key, title in [('top_categories', '一级类目'), ('top_merchants', '商户')]:
        ranks = '、'.join(f"{r['name']}（{r['net']}元）" for r in data[key]) or '无记录'
        lines.append(f'- {title}前五：{ranks}')
    for name, q in queue.items():
        unit = '单' if name in ('未到账', '学校待付款') else '笔'
        extra = f"，另有{q['unknown_amounts']}{unit}金额待核" if q['unknown_amounts'] else ''
        amount_text = '金额待核' if q['count'] and q['unknown_amounts'] == q['count'] else f"已知金额合计{q['amount']}元{extra}"
        lines.append(f"- 当前{name}队列：{q['count']}{unit}，{amount_text}")
    hints = '、'.join(f"{r['flow_id']}（{r['net']}元）" for r in candidates)
    lines.append('- 本月高置信疑似漏报：' + (hints or ('无命中' if available else '缺少跨源核查输入')))
    lines.extend(['', '行动建议', '', *(f'{i}. {a}' for i, a in enumerate(actions[:5], 1))])
    data['markdown'] = '\n'.join(lines) + '\n'
    return data


def write_monthly_digest(home: Path, state: dict, config: dict, *, month: str = '', audit_report: dict | None = None,
                         out_dir: Path | None = None, audit=None, as_of=None, generation_id=None) -> dict:
    data = build_monthly_digest(home, state, config, month=month, audit_report=audit_report,
                                audit=audit, as_of=as_of, generation_id=generation_id)
    path = (out_dir or home / '报告') / f"月度简报_{data['month']}.md"
    write_text(path, data['markdown'])
    return {**data, 'path': str(path)}


def main():
    import argparse
    import json

    from . import api

    parser = argparse.ArgumentParser(description='读取本机台账快照，生成月度简报')
    parser.add_argument('--profile')
    parser.add_argument('--month', default='')
    parser.add_argument('--out-dir', type=Path, help='原子写出Markdown的私有目录')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    ctx = api.context(args.profile)
    state = api.build_state(ctx, use_cache=False)
    params = (ctx['home'], state, ctx['config'])
    if args.out_dir:
        report = write_monthly_digest(*params, month=args.month, out_dir=args.out_dir)
    else:
        report = build_monthly_digest(*params, month=args.month)
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else report['markdown'], end='\n' if args.json else '')


if __name__ == '__main__':
    main()
