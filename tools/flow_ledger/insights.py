"""个人消费及报销周期统计，金额计算保留十进制定点精度。"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from decimal import Decimal
from statistics import median

from .store import FlowError, fmt_money, money, now

SAMPLE = {
    'schema': 'spend-budgets.v1',
    'monthly_total': 3000,
    'monthly_by_category': {'餐饮美食': 1000},
    'annual_by_category': {'差旅住宿': 6000},
}
BANDS = ('0-30天', '31-60天', '61-90天', '90天以上', '日期缺失')
CLOSED = {'内部调整', '自付不报', '学校对公', '条件待核', '已核减结清', '已到账', '历史查重', '已撤销', '原单已撤销', '已报销（本地记录）'}


def _date(value):
    try:
        return date.fromisoformat((value or '')[:10])
    except ValueError:
        return None


def cutoff_date(as_of: str | None = None) -> str:
    return date.fromisoformat((as_of or now())[:10]).isoformat()


def currency_of(flow):
    currency = flow.get('currency') or 'CNY'
    return 'CNY' if currency == '人民币' else currency.upper()


def snapshot_flows(flows, as_of):
    return [f for f in flows if not _date(f.get('occurred_at')) or f['occurred_at'][:10] <= as_of]


def flow_amount(flow):
    return (money(flow.get('amount')) or Decimal(0)).quantize(Decimal('0.01'))


def personal_net(flow, refunds):
    return max(Decimal(0), flow_amount(flow) - refunds.get((currency_of(flow), flow.get('flow_id')), 0))


def refund_amounts(flows):
    refunds = defaultdict(Decimal)
    for f in flows:
        if f.get('refund_of') and not f.get('dup_of'):
            refunds[currency_of(f), f['refund_of']] += flow_amount(f)
    return refunds


def _personal(flows, year='', refunds=None):
    if refunds is None:
        refunds = refund_amounts(flows)
    for f in flows:
        if f.get('classification') != '个人' or f.get('dup_of') or f.get('direction') != '支出':
            continue
        if year and not (f.get('occurred_at') or '').startswith(year):
            continue
        net = personal_net(f, refunds)
        when = _date(f.get('occurred_at'))
        if when:
            yield (
                when,
                f.get('merchant_norm') or f.get('counterparty') or '',
                f.get('spend_category') or '未分类',
                net,
                f.get('flow_id', ''),
            )


def _recurring(rows):
    groups = defaultdict(list)
    for when, merchant, cat, amt, _ in rows:
        if merchant:
            groups[merchant, cat].append((when, amt))
    result = []
    for (merchant, cat), entries in groups.items():
        if len(entries) < 3:
            continue
        entries.sort()
        gap = median([(b[0] - a[0]).days for a, b in zip(entries, entries[1:])])
        periods = [(24, 38, '月度', 12), (50, 70, '双月', 6), (80, 105, '季度', 4)]
        if 0 < gap < 24 and len(set(v for _, v in entries)) == 1:
            periods.append((0, 24, '高频', Decimal(365) / Decimal(str(gap))))
        for lo, hi, label, per_year in periods:
            if lo <= gap <= hi:
                avg = sum(v for _, v in entries) / len(entries)
                result.append(
                    dict(
                        merchant=merchant,
                        category=cat,
                        period=label,
                        count=len(entries),
                        average=fmt_money(avg),
                        latest=str(entries[-1][0]),
                        annualized=fmt_money(avg * per_year),
                    )
                )
                break
    return sorted(result, key=lambda r: (-Decimal(r['annualized']), r['merchant'], r['category']))


def detect_recurring(flows):
    return _recurring(_personal(flows))


def _anomalies(rows):
    categories, months = defaultdict(list), defaultdict(lambda: defaultdict(Decimal))
    for when, merchant, cat, amt, fid in rows:
        categories[cat].append((amt, fid, merchant, when))
        months[when.isoformat()[:7]][merchant, cat] += amt
    singles, spikes = [], []
    for cat, entries in categories.items():
        if len(entries) < 5:
            continue
        values = [e[0] for e in entries]
        center = median(values)
        threshold = center + 3 * median([abs(v - center) for v in values])
        singles.extend(
            dict(flow_id=fid, merchant=merchant, category=cat, date=str(when), net=fmt_money(amt))
            for amt, fid, merchant, when in entries
            if amt >= 200 and amt > threshold
        )
    totals = {m: sum(values.values()) for m, values in months.items()}
    baseline = median(totals.values()) if totals else 0
    for month, total in sorted(totals.items()):
        if total > Decimal('1.6') * baseline:
            top = sorted(months[month].items(), key=lambda pair: (-pair[1], pair[0]))[:3]
            spikes.append(
                dict(
                    month=month,
                    net=fmt_money(total),
                    contributors=[dict(merchant=m, category=c, net=fmt_money(v)) for (m, c), v in top],
                )
            )
    return {'transactions': sorted(singles, key=lambda r: (-Decimal(r['net']), r['flow_id'])), 'months': spikes}


def detect_anomalies(flows):
    return _anomalies(_personal(flows))


def evaluate_budgets(slice_data, home, *, as_of: str | None = None):
    path = home / 'budgets.local.json' if home else None
    if not path or not path.is_file():
        return {'configured': False, 'sample': SAMPLE}
    try:
        cfg = json.loads(path.read_text(encoding='utf-8'))
        if cfg['schema'] != SAMPLE['schema']:
            raise ValueError('schema')
        today = date.fromisoformat(cutoff_date(as_of))
        year = str(slice_data.get('year') or today.year)
        if year == '全部':
            year = str(today.year)
        month = f'{year}-{today.month:02d}'
        used = slice_data.get('monthly_categories', {})
        monthly = {k: Decimal(str(v)) for k, v in used.get(month, {}).items()}
        annual = defaultdict(Decimal)
        for m, cats in used.items():
            if m.startswith(year + '-'):
                for cat, val in cats.items():
                    annual[cat] += Decimal(str(val))
        checks = []
        if 'monthly_total' in cfg:
            checks.append((month, '合计', cfg['monthly_total'], sum(monthly.values(), Decimal(0))))
        for field, period, source in [
            ('monthly_by_category', month, monthly),
            ('annual_by_category', year, annual),
        ]:
            for cat, value in cfg.get(field, {}).items():
                checks.append((period, cat, value, source.get(cat, Decimal(0))))
        rows = []
        for period, cat, value, spent in checks:
            cap = money(value)
            if cap is None or cap <= 0:
                raise ValueError('预算须为正数')
            rows.append(
                dict(
                    period=period,
                    category=cat,
                    budget=fmt_money(cap),
                    spent=fmt_money(spent),
                    remaining=fmt_money(cap - spent),
                    percent=round(float(spent / cap * 100), 1),
                    status='超支' if spent > cap else '预警' if spent >= cap * Decimal('0.8') else '正常',
                )
            )
        return {'configured': True, 'rows': rows}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise FlowError(f'预算配置无效：{exc}') from exc


def aging_active(item, today):
    paid = _date(item.get('付款日期'))
    received = _date(item.get('到账日期'))
    state = item.get('派生状态')
    if paid and paid > today:
        return False
    if received and received > today and state in ('已到账', '已核减结清'):
        return True
    amount = money(item.get('金额'))
    return state not in CLOSED and (amount is None or
        amount > (money(item.get('已到账')) or 0) + (money(item.get('核减金额') or item.get('_deduction')) or 0))


def reimbursement_aging(items, claims, *, as_of: str | None = None):
    today = date.fromisoformat(cutoff_date(as_of))
    dates = defaultdict(list)
    bands = dict.fromkeys(BANDS, 0)
    by_serial = {c.get('学校单号'): c for c in claims}
    cycles = defaultdict(list)
    for item in items:
        paid = _date(item.get('付款日期'))
        received = _date(item.get('到账日期'))
        if paid and paid > today:
            continue
        if aging_active(item, today):
            age = (today - paid).days if paid else None
            bands[BANDS[4 if age is None else 0 if age <= 30 else 1 if age <= 60 else 2 if age <= 90 else 3]] += 1
        for serial in item.get('_serials', ()) or (item.get('学校单号') or '').split('；'):
            if serial in by_serial:
                dates[serial].append((paid, received))
    for serial, claim in by_serial.items():
        observations = dates[serial]
        if claim.get('派生状态') not in ('已到账', '已核减结清'):
            continue
        steps = [
            min((p for p, r in observations if p), default=_date(claim.get('付款日期'))),
            _date(claim.get('申请日期')),
            _date(claim.get('审批完成日')),
            max((r for p, r in observations if r), default=_date(claim.get('到账日期'))),
        ]
        for label, first, last in zip(
            ('付款至申请', '申请至审批', '审批至到账', '付款至到账'),
            [*steps[:3], steps[0]],
            [*steps[1:], steps[3]],
        ):
            if first and last and today >= last >= first:
                cycles[label].append((last - first).days)
    return {
        'bands': bands,
        'cycles': {
            k: dict(count=len(v), mean_days=round(sum(v) / len(v), 2), median_days=median(v))
            for k, v in cycles.items()
        },
    }


CASH_FIELDS = {
    '报销到账': 'reimbursement_cents',
    '奖助学金': 'scholarship_cents',
    '劳务稿酬': 'labor_cents',
    '收入': 'other_income_cents',
    '已登记报销': 'registered_cents',
    '报销候选': 'pending_cents',
    '待确认': 'pending_cents',
    '待判定': 'pending_cents',
}


def indexed_insights(home, year='', *, as_of: str | None = None):
    from . import db

    with db.reader(home) as con:
        con.execute('BEGIN')
        flows = [dict(r) for r in con.execute('SELECT * FROM flow_records')]
        items = [dict(r) for r in con.execute('SELECT * FROM expense_items')]
        for row in items:
            row['_serials'] = json.loads(row['_serials'])
            row['_deduction'] = Decimal(row.get('deduction_cents') or 0) / 100
        claims = [dict(r) for r in con.execute('SELECT * FROM claim_summary')]
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        allocations = [dict(r) for r in con.execute('SELECT * FROM settlement_allocations')] if 'settlement_allocations' in tables else []
        generation = dict(con.execute("SELECT key,value FROM metadata"))
    return compute_insights(dict(flows=flows, items=items, claims=claims, settlement_allocations=allocations, **{
        k: generation[k] for k in ('as_of', 'generation_id') if k in generation
    }), home, year, as_of=as_of)


def compute_insights(state, home, year='', *, as_of: str | None = None):
    cutoff = cutoff_date(as_of or state.get('as_of'))
    groups = defaultdict(list)
    for f in snapshot_flows(state.get('flows', []), cutoff):
        groups[currency_of(f)].append(f)
    groups.setdefault('CNY', [])
    amounts = {currency: _currency_insights(flows, year, home if currency == 'CNY' else None, cutoff)
               for currency, flows in sorted(groups.items())}
    deductions = defaultdict(Decimal)
    for row in state.get('settlement_allocations', []):
        at = _date(row.get('at'))
        if (at is None or str(at) <= cutoff) and (not year or at and str(at).startswith(year)):
            deductions[currency_of(row)] += money(row.get('deduction_amount')) or 0
    for code, amount in deductions.items():
        if code not in amounts:
            amounts[code] = _currency_insights([], year, None, cutoff)
        amounts[code]['deduction'] = fmt_money(amount)
    return {**amounts['CNY'], 'by_currency': amounts, 'as_of': cutoff,
            'generation_id': state.get('generation_id', ''),
            'aging': reimbursement_aging(state.get('items', []), state.get('claims', []), as_of=cutoff)}


def _currency_insights(flows, year, home, cutoff):
    refunds = refund_amounts(flows)
    rows = [r for r in _personal(flows, year, refunds) if r[3]]
    cats = defaultdict(lambda: defaultdict(Decimal))
    cash = defaultdict(
        lambda: dict.fromkeys([*CASH_FIELDS.values(), 'investment_net_out_cents', 'personal_net_cents'], 0)
    )
    for when, _, cat, amt, _ in rows:
        month = str(when)[:7]
        cats[month][cat] += amt
    expenses = {f['flow_id']: f for f in flows if f.get('flow_id') and not f.get('dup_of') and f.get('direction') == '支出'}
    member_net = Decimal(0)
    for f in flows:
        month = (f.get('occurred_at') or '')[:7] if _date(f.get('occurred_at')) else '未知'
        if f.get('dup_of') or not month.startswith(year):
            continue
        bucket = cash[month]
        cls, direction = f.get('classification'), f.get('direction')
        amount = int(100 * flow_amount(f))
        original = expenses.get(f.get('refund_of'))
        if original:
            cls, direction, amount = original.get('classification'), '支出', -amount
        if cls == '个人' and direction == '支出':
            bucket['personal_net_cents'] += amount
        if cls == '成员结清' and direction in ('收入', '支出'):
            member_net += Decimal(amount) / 100 * (1 if direction == '收入' else -1)
        field = CASH_FIELDS.get(cls, '')
        if cls == '投资理财' and direction in ('收入', '支出'):
            bucket['investment_net_out_cents'] += amount * (
                1 if direction == '支出' else -1
            )
        elif field and direction == ('支出' if field in ('registered_cents', 'pending_cents') else '收入'):
            bucket[field] += amount
    for val in cash.values():
        val['net_cents'] = sum(
            v if k in ('reimbursement_cents', 'scholarship_cents', 'labor_cents', 'other_income_cents') else -v
            for k, v in val.items()
        )
    return {
        'deduction': '0.00', 'member_settlement_net': fmt_money(member_net),
        'recurring': _recurring(rows),
        'anomalies': _anomalies(rows),
        'budgets': evaluate_budgets({'year': year, 'monthly_categories': cats}, home, as_of=cutoff),
        'cashflow': [dict(month=m, **cash[m]) for m in sorted(cash)],
    }
