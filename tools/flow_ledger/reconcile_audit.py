"""从内存快照核对余额、覆盖月份和报销链路。"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

from .insights import _date, compute_insights, cutoff_date, currency_of, snapshot_flows
from .store import fmt_money, money, now, owner_names, person_name

ZERO = Decimal(0)
INACTIVE = {'历史查重', '原单已撤销', '已撤销'}


def month_index(month: str) -> int:
    if not re.fullmatch(r'[0-9]{4}-(?:0[1-9]|1[0-2])', month):
        raise ValueError('月份应为YYYY-MM')
    year, number = map(int, month.split('-'))
    return year * 12 + number - 1


def month_name(index: int) -> str:
    year, month = divmod(index, 12)
    return f'{year:04d}-{month + 1:02d}'


def metric(ok: int, total: int) -> dict:
    return {'matched': ok, 'total': total,
            'pct': fmt_money(Decimal(100) * ok / total) if total else None}


def _delta(row):
    value = money(row.get('amount'))
    if value is not None and row.get('direction') in ('收入', '支出'):
        return value if row['direction'] == '收入' else -value
    return None


def _diff(prev, cur):
    delta = _delta(cur)
    before = money(prev.get('balance_after'))
    after = money(cur.get('balance_after'))
    if None not in (before, after, delta):
        return after - before - delta
    return None


def _ordered(rows):
    def loc(row):
        return tuple(map(int, re.findall(r'\d+', row.get('locator', ''))))

    if not any(loc(row) for row in rows):
        return sorted(rows, key=lambda r: r['occurred_at'])
    physical = sorted(rows, key=loc)
    # 日期优先，同日的原表行方向以可验证余额方程作消歧。
    def order(reverse):
        return sorted(reversed(physical) if reverse else physical,
                      key=lambda r: r['occurred_at'][:10])
    forward, backward = order(False), order(True)
    def cost(seq):
        return sum(_diff(p, c) not in (None, ZERO) for p, c in zip(seq, seq[1:]))
    if physical[0]['occurred_at'][:10] > physical[-1]['occurred_at'][:10]:
        return backward
    if physical[0]['occurred_at'][:10] < physical[-1]['occurred_at'][:10]:
        return forward
    return min((forward, backward), key=cost)


def audit_balance_continuity(flows: list[dict], accounts: list[dict]) -> dict:
    grouped = defaultdict(lambda: defaultdict(list))
    for row in flows:
        if row.get('account_id') and _date(row.get('occurred_at')) and row.get('balance_after') not in (None, ''):
            grouped[row['account_id']][row.get('currency') or 'CNY', row.get('source_id', '')].append(row)
    reports, breaks = {}, []
    for account, sources in sorted(grouped.items()):
        stats = {'rows': sum(map(len, sources.values())), 'checked': 0, 'breaks': [],
                 'uncheckable': 0, 'overlapping_boundaries': 0}
        def check(prev, cur, kind):
            diff = _diff(prev, cur)
            if diff is None:
                stats['uncheckable'] += 1
                return
            stats['checked'] += 1
            if diff:
                entry = {'account_id': account, 'kind': kind, 'previous': prev['flow_id'],
                         'current': cur['flow_id'], 'source_id': cur.get('source_id', ''),
                         'previous_source_id': prev.get('source_id', ''), 'date': cur['occurred_at'][:10],
                         'difference': fmt_money(diff)}
                stats['breaks'].append(entry)
                breaks.append(entry)
        by_currency = defaultdict(list)
        for (currency, _), rows in sources.items():
            seq = _ordered(rows)
            for prev, cur in zip(seq, seq[1:]):
                check(prev, cur, '账单内断点')
            by_currency[currency].append((seq[0], seq[-1]))
        for ranges in by_currency.values():
            latest = None
            for start, end in sorted(ranges, key=lambda pair: pair[0]['occurred_at']):
                if latest and latest['occurred_at'] >= start['occurred_at']:
                    stats['overlapping_boundaries'] += 1
                elif latest:
                    gap = month_index(start['occurred_at'][:7]) - month_index(latest['occurred_at'][:7])
                    check(latest, start, '跨账单月份缺口' if gap > 1 else '跨账单边界')
                if latest is None or end['occurred_at'] > latest['occurred_at']:
                    latest = end
        reports[account] = stats
    return {'accounts': reports, 'breaks': breaks, 'checked': sum(v['checked'] for v in reports.values())}


def audit_monthly_coverage(flows: list[dict], accounts: list[dict], sources: list[dict], *, as_of: str = '') -> dict:
    from .coverage import compute_coverage

    return compute_coverage(accounts, sources, flows, as_of=as_of or None)


def _member_review(state, config, payments, flow_map):
    owner = config.get('owner', '')
    reviews, settlement_flows = [], []
    item_types = {'AI费用': 'ai_expense', '待报费用': 'draft_expense', '发票（无费用行）': 'invoice', '付款（未归费用）': 'payment'}
    totals = defaultdict(lambda: [ZERO, ZERO])
    names = set(config.get('members', [])) - owner_names(config)
    for it in state.get('items', []):
        payer, payee = (person_name(it.get(k, ''), config) for k in ('付款人', '收款人'))
        if not owner or not payer or not payee or payer == payee or it.get('派生状态') in INACTIVE:
            continue
        parties = [n for n in (payer, payee) if n != owner]
        if len(parties) != 1 or re.search('[;；、]', payee):
            continue
        member = parties[0]
        names.add(member)
        amount = money(it.get('金额'))
        if amount is not None:
            totals['CNY', member][0] += amount if payer == owner else -amount
        reviews.append({'kind': '付款人与收款人不同', 'member': member, 'item_id': it.get('编号'), 'home': it.get('存放处'),
                        'currency': 'CNY', 'target_kind': item_types.get(it.get('类别')),
                        'amount': fmt_money(amount), 'payer': payer, 'payee': payee})
    seen = set()
    for link in state.get('links', []):
        fid = link.get('flow_id')
        target = (link.get('target_home'), link.get('target_kind'), link.get('target_id'))
        payment = payments.get(target, {})
        f = flow_map.get(fid, {})
        member = person_name(payment.get('_payer', ''), config)
        clue = any(w in (link.get('note', '') + link.get('basis', '')) for w in ('垫付', '出资', '代付'))
        mismatch = (member and member != owner and person_name(f.get('holder', ''), config) == owner
                    and f.get('direction') == '支出')
        if f.get('classification') == '成员结清':
            continue
        if not (clue or mismatch) or (fid, target) in seen:
            continue
        seen.add((fid, target))
        reviews.append({'kind': '流水与台账出资待核', 'flow_id': fid, 'target_id': target[2], 'home': target[0],
                        'target_kind': target[1], 'currency': currency_of(f),
                        'member': member, 'amount': fmt_money(money(link.get('amount') or f.get('amount')))})
        if member and member != owner:
            names.add(member)
            totals[currency_of(f), member]
    for fid, f in flow_map.items():
        if f.get('classification') != '成员结清' or f.get('dup_of'):
            continue
        hits = [n for n in names if n and n in (f.get('counterparty') or '')]
        member = hits[0] if len(hits) == 1 else ''
        signed = _delta(f)
        if member and signed is not None:
            totals[currency_of(f), member][1] += signed
        settlement_flows.append({'flow_id': fid, 'member': member, 'currency': currency_of(f), 'net_received': fmt_money(signed)})
    # 同人同额不能证明对应同一费用；只接受同目标、方向吻合且唯一的结清流水。
    transfers = {r['flow_id']: r for r in settlement_flows}
    by_target = defaultdict(set)
    for link in state.get('links', []):
        if link.get('flow_id') in transfers:
            by_target[link.get('target_home'), link.get('target_kind'), link.get('target_id')].add(link['flow_id'])
    candidates = []
    for row in reviews:
        key = row.get('target_id') or row.get('item_id')
        ids = by_target[row.get('home'), row.get('target_kind'), key]
        amount = money(row['amount'])
        if row.get('payee') == owner and amount is not None:
            amount = -amount
        candidates.append({fid for fid in ids if row.get('member') and transfers[fid]['member'] == row['member']
                           and transfers[fid]['currency'] == row['currency']
                           and amount is not None and amount == money(transfers[fid]['net_received'])})
    uses = Counter(fid for ids in candidates for fid in ids)
    for row, ids in zip(reviews, candidates):
        row['settlement_flow'] = next(iter(ids)) if len(ids) == 1 and uses[next(iter(ids))] == 1 else ''
    by_currency = defaultdict(dict)
    for (currency, member), (advance, settled) in sorted(totals.items()):
        by_currency[currency][member] = dict(advance_net=fmt_money(advance), settlement_net=fmt_money(settled),
                                             unallocated_difference=fmt_money(advance - settled))
    return {'review': reviews, 'settlement_flows': settlement_flows,
            'evidence_closure': metric(sum(bool(r['settlement_flow']) for r in reviews), len(reviews)),
            'by_member': by_currency.get('CNY', {}), 'by_currency': dict(by_currency)}


def audit_reimbursement_closure(state: dict, config: dict) -> dict:
    flows = {f['flow_id']: f for f in state.get('flows', [])}
    payments = {(p['_home'], 'payment', p['payment_id']): p for p in state.get('view', {}).get('payments', [])}
    own = {k for k, p in payments.items() if person_name(p.get('_payer', ''), config) in owner_names(config)}
    matched = {(l.get('target_home'), l.get('target_kind'), l.get('target_id')) for l in state.get('links', [])
               if l.get('target_kind') == 'payment' and flows.get(l.get('flow_id'), {}).get('direction') == '支出'}
    claims = [c for c in state.get('claims', []) if c.get('派生状态') not in INACTIVE]
    comparable = [c for c in claims if c.get('明细差额') or
                  (money(c.get('本地明细金额')) is not None and money(c.get('申报额')) is not None)]
    def agrees(claim):
        declared, details = (money(claim.get(k)) for k in ('申报额', '本地明细金额'))
        return (declared is not None and details is not None and declared == details
                and (not claim.get('明细差额') or money(claim['明细差额']) == ZERO))
    consistent = sum(agrees(c) for c in comparable)
    def is_paid(value):
        return '支付完成' in (value or '') and '未支付完成' not in value
    paid = {c['学校单号'] for c in claims if c.get('学校单号') and is_paid(c.get('学校状态'))}
    paid.update(r['serial_no'] for r in state.get('school_rows', []) if r.get('serial_no') and is_paid(r.get('status_name')))
    paid.update(s['serial_no'] for s in state.get('settlements', []) if s.get('serial_no') and is_paid(s.get('school_status')))
    groups = defaultdict(list)
    for s in state.get('settlements', []):
        if person_name(s.get('payee', ''), config) in owner_names(config) and s.get('serial_no') and (
                s['serial_no'] in paid or is_paid(s.get('school_status'))):
            groups[s['serial_no']].append(s)
    # 学校有本人收款人而结算表缺行时，仍保留在分母中。
    for r in state.get('school_rows', []):
        if is_paid(r.get('status_name')) and owner_names(config).intersection(r.get('payees', '').split('；')):
            groups[r['serial_no']]
    allocations = defaultdict(list)
    for allocation in state.get('settlement_allocations', []):
        if person_name(allocation.get('payee', ''), config) in owner_names(config):
            allocations[allocation.get('serial_no')].append(allocation)
    bank_ids = set()
    exceptions = []
    amount_closed = 0
    bank_hits = 0
    if 'settlement_allocations' not in state:
        references = Counter(fid for rows in groups.values() for fid in {
            fid for s in rows for fid in s.get('flow_id', '').split(';') if fid})
    for serial, rows in sorted(groups.items()):
        amounts = {money(s.get('expected_amount')) for s in rows}
        expected = next(iter(amounts)) if len(amounts) == 1 else None
        deduction = ZERO
        if 'settlement_allocations' in state:
            parts = allocations[serial]
            received = sum((money(a.get('allocated_amount')) or ZERO for a in parts), ZERO)
            deduction = sum((money(a.get('deduction_amount')) or ZERO for a in parts), ZERO)
            ids = {a['flow_id'] for a in parts if a.get('flow_id')
                   and (money(a.get('allocated_amount')) or ZERO) > ZERO
                   and flows.get(a['flow_id'], {}).get('channel') == '银行直付'
                   and flows[a['flow_id']].get('direction') == '收入' and not flows[a['flow_id']].get('dup_of')}
            valid = bool(ids)
        else:
            ids = {fid for s in rows for fid in s.get('flow_id', '').split(';') if fid}
            receipts = [flows.get(fid, {}) for fid in sorted(ids)]
            valid = bool(ids) and all(references[fid] == 1 and f.get('direction') == '收入' and not f.get('dup_of')
                                      and f.get('channel') == '银行直付' and (money(f.get('amount')) or ZERO) > 0
                                      and (not f.get('holder') or person_name(f['holder'], config) in owner_names(config))
                                      for fid, f in zip(sorted(ids), receipts))
            received = sum((money(f.get('amount')) or ZERO for f in receipts if f.get('direction') == '收入'), ZERO)
        if valid:
            bank_ids.update(ids)
            bank_hits += 1
        accounted = valid
        if 'settlement_allocations' in state:
            accounted = bool(parts) and all(a.get('flow_id') in ids if a.get('flow_id')
                                             else a.get('evidence_basis') == 'manual_confirmed' for a in parts)
        balanced = accounted and expected is not None and received + deduction == expected
        amount_closed += int(balanced)
        if not valid or not balanced:
            exceptions.append({'serial_no': serial, 'expected': fmt_money(expected), 'received': fmt_money(received),
                               'deduction': fmt_money(deduction),
                               'difference': fmt_money(expected - received - deduction if expected is not None else None),
                               'bank_evidence_verified': valid, 'amount_closed': balanced})
    inflows = state.get('school_inflows')
    if isinstance(inflows, dict):
        inflows = inflows['rows']
    if inflows is None and 'settlement_allocations' in state:
        from .school_inflows import analyze_school_inflows
        inflows = analyze_school_inflows(list(flows.values()), state.get('school_rows', []),
                                         state.get('settlements', []), state['settlement_allocations'])['rows']
    school_ids = {r['flow_id'] for r in inflows or [] if r.get('flow_id')}
    unmatched = {r['flow_id'] for r in inflows or [] if r.get('flow_id')
                 and r.get('classification') == '报销到账' and not r.get('matched_serials')}
    if inflows is None:
        unmatched = {s['flow_id'] for s in state.get('settlements', [])
                     if not s.get('serial_no') and s.get('flow_id')}
        school_ids = bank_ids | unmatched
    counts = {
        '学校已付本人单': metric(len(groups), len(paid | set(groups))),
        '有银行证据单': metric(bank_hits, len(groups)),
        '金额完全闭合单': metric(amount_closed, len(groups)),
        '银行流水条数': metric(len(bank_ids), len(school_ids | bank_ids)),
        '未挂单报销入账数': metric(len(unmatched), len({r['flow_id'] for r in inflows or []
                                                if r.get('classification') == '报销到账'} | unmatched | bank_ids)),
    }
    return {'counts': counts, 'payment_match': metric(len(own & matched), len(own)),
            'claim_consistency': {**metric(consistent, len(comparable)), 'unverifiable': len(claims) - len(comparable),
                                  'without_difference_flag': metric(sum(not c.get('明细差额') or money(c.get('明细差额')) == ZERO
                                                                        for c in claims), len(claims))},
            'bank_closure': {**metric(len(groups) - len(exceptions), len(groups)),
                            'bank_evidence': metric(bank_hits, len(groups)), 'exceptions': exceptions},
            'members': _member_review(state, config, payments, flows)}


def run_full_audit(home: Path, state: dict, config: dict, *, as_of: str = '') -> dict:
    as_of = cutoff_date(as_of or state.get('as_of'))
    accounts = state.get('accounts', [])
    raw_flows = state.get('flows', [])
    coverage = audit_monthly_coverage(raw_flows, accounts, state.get('sources', []), as_of=as_of)
    flows = snapshot_flows(raw_flows, as_of)
    state = dict(state, flows=flows)
    if 'settlement_allocations' in state:
        state['settlement_allocations'] = [a for a in state['settlement_allocations']
                                           if not _date(a.get('at')) or a['at'][:10] <= as_of]
    if 'school_inflows' in state:
        inflows = state['school_inflows']
        if isinstance(inflows, dict):
            inflows = inflows['rows']
        state['school_inflows'] = snapshot_flows(inflows, as_of)
    balance = audit_balance_continuity(flows, accounts)
    closure = audit_reimbursement_closure(state, config)
    covered = coverage['summary']['covered_account_months']
    expected = coverage['summary']['expected_account_months']
    missing = expected - covered
    personal = [f for f in flows if not f.get('dup_of') and f.get('classification') == '个人' and f.get('direction') == '支出']
    active = [f for f in flows if not f.get('dup_of') and f.get('direction') == '支出']
    pending = sum(f.get('classification') in ('待判定', '待确认', '报销候选', '', None) for f in active)
    checked = balance['checked']
    dimensions = {'余额连续性': metric(checked - len(balance['breaks']), checked),
                  '账单覆盖完整度': metric(covered, covered + missing),
                  '报销单零差额率': closure['claim_consistency'].copy(),
                  '分类覆盖率': metric(sum(f.get('spend_category') not in (None, '', '未分类') for f in personal), len(personal)),
                  '待核异常收敛度': metric(len(active) - pending, len(active))}
    # 无分母不给分，避免空账本被判满分；同时显示不可评价的维度。
    comparable_flows = sum(v['rows'] for v in balance['accounts'].values())
    excluded = {'余额连续性': len(flows) - comparable_flows, '账单覆盖完整度': 0,
                '报销单零差额率': len(state.get('claims', [])) - closure['claim_consistency']['total'],
                '分类覆盖率': len(flows) - len(personal), '待核异常收敛度': len(flows) - len(active)}
    unchecked = sum(v['uncheckable'] + v['overlapping_boundaries'] for v in balance['accounts'].values())
    for label, dim in dimensions.items():
        dim['points'] = fmt_money(Decimal(20) * dim['matched'] / dim['total'] if dim['total'] else ZERO)
        dim.update(maximum=20, numerator=dim['matched'], denominator=dim['total'],
                   score=float(dim['points']), max_score=20, rate=dim['matched'] / dim['total'] if dim['total'] else None,
                   as_of=as_of, excluded_count=excluded[label],
                   unverifiable_count=unchecked if label == '余额连续性' else dim.get('unverifiable', 0))
    recommendations = []
    for count, priority, action in [
        (len(balance['breaks']), 1, '按断点前后流水编号逐行核对原账单'),
        (len(closure['bank_closure']['exceptions']), 1, '按学校单号对照本人应收份额和银行凭证'),
        (closure['claim_consistency']['total'] - closure['claim_consistency']['matched'], 1, '核查申报额与本地明细差额'),
        (sum(not r['settlement_flow'] for r in closure['members']['review']), 2, '逐笔核实垫付人、最终收款人与结清凭证'),
        (missing, 2, '按账户补齐断档、滞后或从未导入的账单'),
        (pending, 3, '复核待判定支出和报销候选'),
        (len(personal) - dimensions['分类覆盖率']['matched'], 3, '按商户补充未分类消费规则')]:
        if count:
            recommendations.append({'priority': priority, 'action': action, 'count': count})
    insights = compute_insights(state, None, as_of=as_of)
    return {'as_of': as_of, 'generation_id': state.get('generation_id', ''),
            'aging': insights['aging'], 'settlement_by_currency': {
                c: {k: summary[k] for k in ('deduction', 'member_settlement_net')}
                for c, summary in insights['by_currency'].items()
            }, 'cashflow_by_currency': {
                c: summary['cashflow'] for c, summary in insights['by_currency'].items()
            }, 'balance_continuity': balance, 'monthly_coverage': coverage, 'reimbursement_closure': closure,
            'health_score': float(sum(Decimal(v['points']) for v in dimensions.values())),
            'dimensions': dimensions, 'recommendations': recommendations}

