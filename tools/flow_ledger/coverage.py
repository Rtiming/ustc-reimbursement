"""按账单声明区间计算完整覆盖；交易发生日和单笔证据只产生观测。"""
from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, datetime, timedelta

from .store import BEIJING


def _date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _next(day):
    return day.replace(day=calendar.monthrange(day.year, day.month)[1]) + timedelta(days=1)


def _months(start, end):
    while start and end and start <= end:
        yield start.strftime('%Y-%m')
        start = _next(start).replace(day=1)


def wallet_accounts(accounts, channel, holder):
    prefix = {'微信支付': 'ACC-WECHAT-BALANCE-', '支付宝': 'ACC-ALIPAY-BALANCE-'}.get(channel)
    if not prefix:
        return []
    return [a['account_id'] for a in accounts if a.get('holder') == holder and a['account_id'].startswith(prefix)]


def compute_coverage(accounts: list[dict], sources: list[dict], flows: list[dict], *, as_of=None) -> dict:
    today = date.fromisoformat(as_of) if as_of else datetime.now(BEIJING).date()
    cutoff = today if _next(today) == today + timedelta(days=1) else today.replace(day=1) - timedelta(days=1)
    registry = {a['account_id']: a for a in accounts}
    observed, attached, dates = defaultdict(set), defaultdict(set), defaultdict(list)
    source_ids, bases = defaultdict(set), defaultdict(set)
    for f in flows:
        aid, when = f.get('account_id'), _date(f.get('occurred_at'))
        if when is None:
            continue
        refs = {ref.partition('@')[0] for ref in (f.get('source_refs') or '').split(';') if ref}
        if f.get('source_id'):
            refs.add(f['source_id'])
        for sid in refs:
            dates[sid].append(when)
            if aid:
                attached[sid].add(aid)
        if aid and when <= today:
            source_ids[aid].update(refs)
            registry.setdefault(aid, {'account_id': aid, 'holder': f.get('holder', '')})
            observed[aid].add(when.strftime('%Y-%m'))

    spans, full, partial, zero = defaultdict(list), defaultdict(set), defaultdict(set), defaultdict(set)
    for s in sources:
        if s.get('status') not in ('', None, '已导入'):
            continue
        sid, channel = s.get('source_id', ''), s.get('channel')
        start, end = _date(s.get('period_start')), _date(s.get('period_end'))
        assigned = s.get('account_id', '')
        if not assigned and s.get('note', '').startswith('整份属于'):
            assigned = s['note'].removeprefix('整份属于')
        if assigned:
            ids = [a.strip() for a in assigned.split(';')]
        elif channel in ('微信支付', '支付宝'):
            ids = wallet_accounts(registry.values(), channel, s.get('holder'))
        else:
            ids = attached[sid] if len(attached[sid]) == 1 else []
        kind = s.get('source_kind') or ('order_export' if s.get('kind') == '平台订单' else 'full_statement')
        basis = s.get('period_basis')
        if not basis:
            # 旧导入在表头缺期时回填原文件交易极值。只有完整行集能够排除这一回退。
            days = dates[sid]
            complete_rows = str(len(days)) == str(s.get('rows', ''))
            declared = (days and complete_rows and s.get('parser') in ('wechat_bill', 'alipay_bill')
                        and (start, end) != (min(days), max(days)))
            basis = 'declared' if declared else 'inferred' if days else 'unknown'
        explicit = {m for m in (s.get('coverage_months') or '').split(';')
                    if len(m) == 7 and _date(m + '-01') and m <= today.strftime('%Y-%m')}
        months = set(_months(start, min(end, today))) if start and end else set()
        for aid in ids:
            if aid not in registry or (s.get('holder') and registry[aid].get('holder') != s['holder']):
                continue
            if sid:
                source_ids[aid].add(sid)
            bases[aid].add(basis)
            if kind == 'partial_statement':
                partial[aid].update(explicit or months)
            elif kind == 'fast_channel':
                observed[aid].update(explicit)
                observed[aid].update(d.strftime('%Y-%m') for d in (start, end) if d and d <= today)
            elif kind == 'full_statement' and basis in ('declared', 'zero_month'):
                full[aid].update(explicit)
                if basis == 'zero_month':
                    zero[aid].update(explicit)
                    if not explicit and start and end:
                        zero[aid].update(m for m in months if start <= _date(m + '-01')
                                         and _next(_date(m + '-01')) - timedelta(days=1) <= min(end, today))
                if not s.get('coverage_months') and start and end and start <= end and start <= today:
                    spans[aid].append((start, min(end, today)))

    rows = {}
    target = cutoff.strftime('%Y-%m')
    for aid, a in sorted(registry.items()):
        merged = []
        for start, end in sorted(spans[aid]):
            if merged and start <= merged[-1][1] + timedelta(days=1):
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        for start, end in merged:
            for m in _months(start, end):
                left = _date(m + '-01')
                right = _next(left) - timedelta(days=1)
                (full if start <= left and right <= end else partial)[aid].add(m)
        covered = sorted(m for m in full[aid] if m <= target)
        first, last = (covered[0], covered[-1]) if covered else (None, None)
        end = min(_date(a.get('active_to')) or cutoff, cutoff)
        visible = sorted(observed[aid] | full[aid] | partial[aid])
        start = _date(a.get('active_from'))
        if first:
            start = _date(first + '-01')
        elif start is None and visible:
            start = _date(visible[0] + '-01')
        missing = sorted(set(_months(start, end)) - full[aid])
        gaps = [m for m in missing if first and first < m < last]
        stale = sum(m > last for m in missing) if last else None
        rows[aid] = dict(account_id=aid, holder=a.get('holder', ''), kind=a.get('kind', ''),
                         institution=a.get('institution', ''), covered_months=covered,
                         all_covered_months=sorted(full[aid]), observed_months=sorted(observed[aid]),
                         partial_months=sorted(partial[aid] - full[aid]), zero_months=sorted(zero[aid]),
                         gap_months=gaps, stale_months=stale, missing_months=missing,
                         first_covered=first, last_covered=last, source_ids=sorted(source_ids[aid]),
                         period_bases=sorted(bases[aid]))
    never = [aid for aid, row in rows.items() if not row['covered_months']]
    count = sum(len(row['covered_months']) for row in rows.values())
    return dict(schema='flow-coverage.v1', as_of=today.isoformat(), as_of_month=today.strftime('%Y-%m'),
                target_complete_month=target, accounts=rows,
                summary=dict(total_accounts=len(rows), covered_accounts=len(rows)-len(never),
                             never_covered_accounts=never, covered_account_months=count,
                             expected_account_months=count + sum(len(r['missing_months']) for r in rows.values()),
                             gap_account_months=sum(len(r['gap_months']) for r in rows.values()),
                             stale_account_months=sum(r['stale_months'] or 0 for r in rows.values())))
