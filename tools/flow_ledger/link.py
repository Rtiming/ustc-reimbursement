"""把流水归到现有台账的付款或费用，标出资金扣款重复、退款对应和平台订单关联。

LINK_RULES按顺序执行；每条规则只处理还没归上的流水，一条流水只归一处。
自动结果每次从原始观测与人工决定确定性重算（confirmed_by以`rule:`开头）；人工确认的保留不动。
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime
from typing import NamedTuple
from decimal import Decimal

from .accounts import resolve_all
from .store import day, extract_effective_merchant, money, norm_ref, parse_time, stable_id

WINDOW_DAYS = {'借记卡': 3, '信用卡': 7}
OFFSET_MAX_HOURS = 16           # 平台记时与北京时间最多差这么多整小时
OFFSET_TOLERANCE_S = 120        # 整小时之外允许的秒数（下单与扣款间隔）
DISCOUNT_MAX = Decimal('1.00')  # 立减让实付比台账少，最多少这么多
WALLET_CHANNELS = {'微信支付', '支付宝', '京东支付'}

# 钱包里记为“不计收支”的资金流转，对应到银行卡明细里的真实借贷方向
WALLET_OUTFLOW_TO_BANK_DEBIT = ('充值', '单次转入', '自动转入', '转入', '还款')
WALLET_INFLOW_TO_BANK_CREDIT = ('提现', '转出到银行卡', '转出')


def _spend(f: dict, linked: set) -> bool:
    """可参与唯一候选匹配的支出：还没归上、不是资金扣款重复、不是转给自己。"""
    if f['flow_id'] in linked or f['direction'] != '支出' or f.get('dup_of'):
        return False
    holder, counterparty = f.get('holder', ''), (f.get('counterparty') or '').strip()
    return not (holder and counterparty.startswith(holder))


def _payment_index(view: dict) -> dict:
    index = defaultdict(list)
    for p in view['payments']:
        if p['_ref']:
            index[p['_ref']].append(('payment', p['_home'], p['payment_id'], p))
        parts = p['payment_id'].split('-', 2)
        if len(parts) == 3 and len(parts[2]) >= 16 and parts[2] != p['_ref']:
            index[norm_ref(parts[2])].append(('payment', p['_home'], p['payment_id'], p))
    for r in view.get('ai_recharges', []):
        for key in ('txn_ref', 'platform_order'):
            ref = norm_ref(r.get(key, ''))
            if len(ref) >= 8:
                index[ref].append(('ai_recharge', r['_home'], r['_id'], r))
    for e in view['ai_expenses']:
        if e.get('payment_ids'):
            continue  # 已引用台账付款的，经付款归上
        for key in ('txn_ref', 'order_ref'):
            ref = norm_ref(e.get(key, ''))
            if len(ref) >= 8:
                index[ref].append(('ai_expense', e['_home'], e['expense_id'], e))
    return index


def amt(value) -> str:
    """金额比较键：统一两位小数（微信写200，台账写200.00）。"""
    m = money(value)
    return '' if m is None else f'{m:.2f}'


def ref_variants(ref: str) -> set[str]:
    """同一编号的不同写法：闲鱼订单号在支付宝商家订单号里带“T200P”这类前缀。"""
    ref = norm_ref(ref)
    if len(ref) < 8:
        return set()
    out = {ref}
    stripped = re.sub(r'^T\d{3}P', '', ref)
    if len(stripped) >= 8:
        out.add(stripped)
    return out


class FlowFacts(NamedTuple):
    when: datetime | None
    amount: Decimal | None
    day: str
    amount_key: str


def _flow_facts(flows):
    result = {}
    for f in flows:
        date = f['occurred_at']
        amount = money(f['amount'])
        result[f['flow_id']] = FlowFacts(parse_time(date[:19]), amount, day(date), amt(amount))
    return result


def rule_strong_ref(flows, view, linked, ctx):
    """同一强编号：渠道交易号、商户订单号对上台账付款流水号或AI费用的流水号、订单号。"""
    facts = ctx.get('facts') or _flow_facts(flows)
    index = _payment_index(view)
    out = []
    for f in flows:
        if f['flow_id'] in linked or f['direction'] != '支出' or f.get('dup_of'):
            continue
        hits = {}
        for key in ('txn_ref', 'merchant_order_ref', 'platform_order_ref'):
            for ref in ref_variants(f.get(key, '')):
                for target in index.get(ref, []):
                    hits[(target[0], target[1], target[2])] = target
        def payer(kind, row):
            return row.get('_payer') or (ctx.get('owner', '') if kind == 'ai_recharge' else row.get('payer', ''))
        if any(f.get('holder') and payer(kind, row) and f['holder'] != payer(kind, row)
               for kind, _, _, row in hits.values()):
            ctx['queue'].append(dict(flow_id=f['flow_id'], problem='强编号持有人冲突',
                                     targets=sorted(f'{h}:{k}:{t}' for k,h,t in hits)))
            continue
        for preferred in ('payment', 'ai_expense'):  # 同号对上几处时：付款 > AI费用 > AI充值（同一笔钱的不同记法）
            if len(hits) > 1 and any(k == preferred for k, _, _ in hits):
                hits = {k: v for k, v in hits.items() if k[0] == preferred}
        if len(hits) == 1:
            kind, home, tid, row = next(iter(hits.values()))
            ledger_amount = row.get('_amount')
            note = ''
            if ledger_amount is not None and facts[f['flow_id']].amount != ledger_amount:
                note = f'金额不同：流水{f["amount"]}，台账{ledger_amount}'
            out.append(_link(f, kind, home, tid, '支付记录', '同编号', 'strong_ref', note))
        elif len(hits) > 1:
            ctx['queue'].append({'flow_id': f['flow_id'], 'problem': '同编号对上多处台账',
                                 'targets': sorted(f'{h}:{k}:{t}' for k, h, t in hits)})
    return out


def rule_unique_time_amount(flows, view, linked, ctx):
    """台账付款没有流水号时：同付款人、同金额、同一分钟，且两边都唯一。"""
    facts = ctx.get('facts') or _flow_facts(flows)
    taken = {(l['target_kind'], l['target_home'], l['target_id']) for l in ctx['links']}
    cands = defaultdict(list)
    for p in view['payments']:
        if p['_ref'] or ('payment', p['_home'], p['payment_id']) in taken or p['_amount'] is None:
            continue
        when = parse_time(p.get('date', ''))
        if when and len((p.get('date') or '').strip()) > 10:
            cands[(p['_payer'], amt(p['_amount']), when.strftime('%Y-%m-%d %H:%M'))].append(p)
    by_key = defaultdict(list)
    for f in flows:
        if not _spend(f, linked):
            continue
        when = facts[f['flow_id']].when
        if when:
            by_key[(f['holder'], facts[f['flow_id']].amount_key, when.strftime('%Y-%m-%d %H:%M'))].append(f)
    out = []
    for key, fs in by_key.items():
        ps = cands.get(key, [])
        if len(fs) == 1 and len(ps) == 1:
            p = ps[0]
            out.append(_link(fs[0], 'payment', p['_home'], p['payment_id'], '支付记录', '唯一候选（付款人、金额、时间到分钟）',
                             'unique_time_amount'))
        elif ps:
            ctx['queue'].append({'flow_id': ','.join(f['flow_id'] for f in fs), 'problem': '同人同额同分钟有多个候选',
                                  'targets': sorted(f'{p["_home"]}:payment:{p["payment_id"]}' for p in ps)})
    return out


def _wallet_bank_direction(f: dict) -> str:
    """钱包流水在绑定银行卡上的真实资金方向（覆盖支出、收入及不计收支的充值/提现/还款/理财申赎）。"""
    d = f.get('direction', '')
    if d in {'支出', '收入'}:
        return d
    if d != '不计收支':
        return ''
    kind = f.get('kind', '')
    text = f'{kind} {f.get("counterparty", "")} {f.get("description", "")}'
    if kind in {'提现'} or any(w in text for w in WALLET_INFLOW_TO_BANK_CREDIT):
        return '收入'
    if kind in {'充值', '还款'} or any(w in text for w in WALLET_OUTFLOW_TO_BANK_DEBIT):
        return '支出'
    return ''


def mark_funding_legs(flows, accounts, config, facts=None):
    """微信、支付宝、京东付款或充值/提现/还款经某张银行卡扣入账时，把银行侧重复行标成`dup_of`：

    1. 精确一对一匹配：同卡、同经济方向（含钱包`不计收支`的充值/转入/还款→银行支出、提现/转出→银行收入）、同金额，
       日期窗口内优先通道标记命中者与最近日期；
    2. 组合支付部分扣款匹配：钱包一条`组合支付`（如`余额宝+建行9999`共1,180元）拆出的银行侧扣款（如1,111.68元），
       按银行卡匹配＋金额小于钱包总额＋同日±1天＋唯一且银行附言含钱包通道标记匹配。
    """
    if facts is None:
        facts = _flow_facts(flows)
    funding_cache = {}
    kinds = {a['account_id']: a.get('kind', '') for a in accounts}
    markers = config.get('bank_wallet_counterparties') or ['财付通', '支付宝', '京东支付', '网银在线', '银联']
    wallets = defaultdict(list)
    combo_wallets = defaultdict(list)  # (bank_acc, direction, date) -> [wallet_flow]
    for f in flows:
        if f['channel'] not in WALLET_CHANNELS:
            continue
        bdir = _wallet_bank_direction(f)
        if not bdir:
            continue
        key = (f.get('funding_text', ''), f.get('holder', ''), f['channel'])
        if key not in funding_cache:
            funding_cache[key] = resolve_all(key[0], key[1], accounts, channel=key[2])
        all_accs = list(funding_cache[key])
        primary = f.get('account_id', '')
        if primary and primary not in all_accs:
            all_accs.insert(0, primary)
        if primary:
            wallets[(primary, bdir, facts[f['flow_id']].amount_key)].append(f)
        # 组合支付：若资金方式里包含多个账户（如余额宝＋建行9999），登记其银行卡腿供部分扣款匹配
        if len(all_accs) >= 2 and bdir == '支出':
            for acc in all_accs:
                if kinds.get(acc) in {'借记卡', '信用卡', '银行卡'}:
                    combo_wallets[(acc, bdir)].append(f)

    taken = {f['dup_of'] for f in flows if f.get('dup_of')}
    banks = defaultdict(list)
    unmatched_banks = []
    for f in flows:
        if f['channel'] in WALLET_CHANNELS or f.get('dup_of') or f['direction'] not in {'支出', '收入'}:
            continue
        key = (f['account_id'], f['direction'], facts[f['flow_id']].amount_key)
        if key in wallets:
            banks[key].append(f)
        else:
            unmatched_banks.append(f)

    changed = 0
    queue = []
    for key, rows in banks.items():
        pool = [w for w in wallets[key] if w['flow_id'] not in taken]
        for f in sorted(rows, key=lambda r: r['occurred_at']):
            when = facts[f['flow_id']].when
            if not when:
                continue
            text = f'{f.get("counterparty", "")} {f.get("description", "")} {f.get("note", "")}'
            has_marker = any(m in text for m in markers)
            days = WINDOW_DAYS.get(kinds.get(f['account_id'], ''), 3) + (2 if has_marker else 0)
            cands = []
            for w in pool:
                wt = facts[w['flow_id']].when
                if not wt:
                    continue
                gap_days = (when.date() - wt.date()).days
                if -1 <= gap_days <= days:
                    # 优先通道一致（银行附言含支付宝/财付通与钱包渠道对应），其次日期差与时间差
                    ch_match = 0 if (
                        (w['channel'] == '支付宝' and '支付宝' in text) or
                        (w['channel'] == '微信支付' and ('财付通' in text or '微信' in text or '零钱' in text)) or
                        (w['channel'] == '京东支付' and ('京东' in text or '网银在线' in text))
                    ) else 1
                    # 银行写“转账汇款”而钱包写消费时避免误配，优先方向/类型相容
                    is_wallet_nondir = 1 if w.get('direction') == '不计收支' else 0
                    score = (ch_match, abs(gap_days), is_wallet_nondir, abs((when - wt).total_seconds()))
                    cands.append((score, w))
            if not cands:
                continue
            cands.sort(key=lambda item: item[0])
            best = cands[0][1]
            f['dup_of'] = best['flow_id']
            pool.remove(best)
            taken.add(best['flow_id'])
            changed += 1

    # 第二步：组合支付银行部分扣款（0 < bank_amount < wallet_amount，同卡同日±1且唯一）
    for f in sorted(unmatched_banks, key=lambda r: r['occurred_at']):
        if f.get('dup_of') or f['direction'] != '支出':
            continue
        cands_w = combo_wallets.get((f['account_id'], '支出'))
        if not cands_w:
            continue
        when = facts[f['flow_id']].when
        bamt = facts[f['flow_id']].amount
        if not when or bamt is None:
            continue
        text = f'{f.get("counterparty", "")} {f.get("description", "")} {f.get("note", "")}'
        if not any(m in text for m in markers):
            continue
        hits = []
        for w in cands_w:
            wt = facts[w['flow_id']].when
            wamt = facts[w['flow_id']].amount
            if not wt or wamt is None or not (Decimal('0') < bamt < wamt):
                continue
            if abs((when.date() - wt.date()).days) <= 1:
                if (w['channel'] == '支付宝' and '支付宝' in text) or (w['channel'] == '微信支付' and ('财付通' in text or '微信' in text)):
                    hits.append(w)
        if len(hits) == 1:
            f['dup_of'] = hits[0]['flow_id']
            changed += 1
    return changed, queue


def compatible_refund(refund, original):
    holders = refund.get('holder'), original.get('holder')
    return (not all(holders) or holders[0] == holders[1]) and (
        (refund.get('currency') or 'CNY') == (original.get('currency') or 'CNY'))


def mark_refunds(flows, facts=None):
    """退款流水指向原支出（不超退，先跳过已标资金腿重复的银行退款行）：
    1. 同交易号、商户订单号或平台订单号（含闲鱼T200P前缀变体）；
    2. 无强编号时：同渠道、同非空对手、0 < 退款额 <= 原支出未退余额、在原支出后0–60天内且唯一。
    """
    if facts is None:
        facts = _flow_facts(flows)
    by_ref = defaultdict(list)
    by_channel_cp = defaultdict(list)
    remaining: dict[str, Decimal] = {}
    for f in flows:
        if f['direction'] == '支出' and not f.get('dup_of'):
            m = facts[f['flow_id']].amount
            if m is not None and m > 0:
                remaining[f['flow_id']] = m
            for key in ('txn_ref', 'merchant_order_ref', 'platform_order_ref'):
                for ref in ref_variants(f.get(key, '')):
                    by_ref[ref].append(f)
            cp = (f.get('counterparty') or '').strip()
            if cp and cp != '/':
                by_channel_cp[(f['channel'], cp)].append(f)

    for f in flows:
        original = f.get('refund_of')
        if original in remaining and not f.get('dup_of'):
            remaining[original] -= facts[f['flow_id']].amount or 0
    changed = 0
    unmatched_refunds = []
    # 第一轮：强编号匹配
    for f in flows:
        if f['kind'] != '退款' or f.get('dup_of') or f.get('refund_of'):
            continue
        ramt = facts[f['flow_id']].amount
        if ramt is None or ramt <= 0:
            continue
        matched = False
        for key in ('txn_ref', 'merchant_order_ref', 'platform_order_ref'):
            for ref in ref_variants(f.get(key, '')):
                originals = [o for o in by_ref.get(ref, [])
                             if compatible_refund(f, o) and o['flow_id'] != f['flow_id'] and remaining.get(o['flow_id'], Decimal('0')) >= ramt]
                if len(originals) == 1:
                    orig = originals[0]
                    f['refund_of'] = orig['flow_id']
                    remaining[orig['flow_id']] -= ramt
                    changed += 1
                    matched = True
                    break
            if matched:
                break
        if not matched:
            unmatched_refunds.append(f)

    # 第二轮：同渠道、同商户、在原支出后0–60天内、未退余额足够且唯一
    for f in sorted(unmatched_refunds, key=lambda r: r['occurred_at']):
        cp = (f.get('counterparty') or '').strip()
        ramt = facts[f['flow_id']].amount
        rtime = facts[f['flow_id']].when
        if not cp or cp == '/' or ramt is None or not rtime:
            continue
        cands = []
        for o in by_channel_cp.get((f['channel'], cp), []):
            if not compatible_refund(f, o) or o['flow_id'] == f['flow_id'] or remaining.get(o['flow_id'], Decimal('0')) < ramt:
                continue
            otime = facts[o['flow_id']].when
            if not otime:
                continue
            gap_s = (rtime - otime).total_seconds()
            if -60 <= gap_s <= 60 * 86400:
                cands.append((abs(gap_s), o))
        # 先看同额唯一，再看全局唯一（避免同商户多笔消费时错挂）
        exact = [o for _, o in cands if facts[o['flow_id']].amount == ramt]
        pick = exact if len(exact) == 1 else ([o for _, o in cands] if len(cands) == 1 else [])
        if len(pick) == 1:
            orig = pick[0]
            f['refund_of'] = orig['flow_id']
            remaining[orig['flow_id']] -= ramt
            changed += 1
    return changed


def rule_unique_day_amount(flows, view, linked, ctx):
    """台账没记流水号的付款、AI费用、AI充值：同一人、同一天、同金额，两边都只有一条才归上。"""
    facts = ctx.get('facts') or _flow_facts(flows)
    taken = {(l['target_kind'], l['target_home'], l['target_id']) for l in ctx['links']}
    cands = defaultdict(list)

    def add(kind, home, tid, payer, amount, when_text, row):
        if (kind, home, tid) in taken or amount is None or not day(when_text):
            return
        cands[(payer, amt(amount), day(when_text))].append((kind, home, tid, row))
    for p in view['payments']:
        add('payment', p['_home'], p['payment_id'], p['_payer'], p['_amount'], p.get('date', ''), p)
    for e in view['ai_expenses']:
        if not e.get('payment_ids') and not norm_ref(e.get('txn_ref', '')):
            add('ai_expense', e['_home'], e['expense_id'], e['_payer'], e['_amount'], e.get('pay_date', ''), e)
    owner = ctx.get('owner', '')
    for r in view.get('ai_recharges', []):
        if not norm_ref(r.get('txn_ref', '')):
            add('ai_recharge', r['_home'], r['_id'], owner, r['_amount'], r.get('paid_at', ''), r)
    by_key = defaultdict(list)
    for f in flows:
        if not _spend(f, linked):
            continue
        by_key[(f['holder'], facts[f['flow_id']].amount_key, facts[f['flow_id']].day)].append(f)
    out = []
    for key, fs in by_key.items():
        ts = cands.get(key, [])
        if len(fs) == 1 and len(ts) == 1:
            kind, home, tid, _ = ts[0]
            out.append(_link(fs[0], kind, home, tid, '支付记录', '唯一候选（付款人、金额、同一天）', 'unique_day_amount'))
        elif ts:
            for f in fs:
                ctx['queue'].append(dict(flow_id=f['flow_id'], problem='同人同日同额有多个候选',
                                         targets=sorted(f'{h}:{k}:{t}' for k,h,t,_ in ts)))
    return out


def _org(name: str) -> str:
    return re.split(r'[（(/／]', name or '', maxsplit=1)[0].strip()


def same_org(a: str, b: str) -> bool:
    """账单里的对方简称与台账收款方全称：短的至少4个字且包含在长的里。"""
    short, long = sorted((_org(a), _org(b)), key=len)
    return len(short) >= 4 and short in long


def hour_offset(flow_time, ledger_time) -> int | None:
    secs = (flow_time - ledger_time).total_seconds()
    hours = round(secs / 3600)
    if abs(hours) <= OFFSET_MAX_HOURS and abs(secs - hours * 3600) <= OFFSET_TOLERANCE_S:
        return hours
    return None


def rule_platform_offset(flows, view, linked, ctx):
    """台账抄的是平台自己的时间（如DeepSeek充值记录比北京时间早15小时），花呗立减又让实付少几角：
    同付款人、对方与台账收款方同名、实付不高于台账且最多少1元、两边时间差是整小时（±2分钟），两边都唯一才归上。"""
    facts = ctx.get('facts') or _flow_facts(flows)
    taken = {(l['target_kind'], l['target_home'], l['target_id']) for l in ctx['links']}
    by_payer = defaultdict(list)
    for p in view['payments']:
        when = parse_time(p.get('date', ''))
        if ('payment', p['_home'], p['payment_id']) in taken or p['_amount'] is None or not when \
                or len((p.get('date') or '').strip()) <= 10:
            continue
        by_payer[p['_payer']].append((p, when))
    forward, backward = defaultdict(list), defaultdict(list)
    for f in flows:
        if not _spend(f, linked) or f['holder'] not in by_payer:
            continue
        paid, when = facts[f['flow_id']].amount, facts[f['flow_id']].when
        if paid is None or not when:
            continue
        for p, ptime in by_payer[f['holder']]:
            if not 0 <= p['_amount'] - paid <= DISCOUNT_MAX or not same_org(f.get('counterparty', ''), p.get('payee', '')):
                continue
            hours = hour_offset(when, ptime)
            if hours is None:
                continue
            forward[f['flow_id']].append((f, p, hours))
            backward[(p['_home'], p['payment_id'])].append(f['flow_id'])
    out = []
    for fid, hits in forward.items():
        f, p, hours = hits[0]
        if len(hits) == 1 and len(backward[(p['_home'], p['payment_id'])]) == 1:
            less = p['_amount'] - facts[f['flow_id']].amount
            note = f'时差{hours}小时' + (f'，实付比台账少{less:.2f}元（立减）' if less else '')
            out.append(_link(f, 'payment', p['_home'], p['payment_id'], '支付记录',
                             '唯一候选（同商户、整小时时差、实付差≤1元）', 'platform_offset', note))
    return out


LINK_RULES = [rule_strong_ref, rule_unique_time_amount, rule_unique_day_amount, rule_platform_offset]


def _link(flow, kind, home, target_id, role, basis, rule, note=''):
    return {'link_id': stable_id('LK', flow['flow_id'], kind, home, target_id), 'flow_id': flow['flow_id'],
            'target_home': home, 'target_kind': kind, 'target_id': target_id, 'role': role, 'amount': flow['amount'],
            'basis': basis, 'rule': rule, 'confirmed_by': f'rule:{rule}', 'at': flow['occurred_at'], 'note': note}


def link_orders(orders: list[dict], flows: list[dict], existing: list[dict]) -> tuple[list[dict], list[dict]]:
    """平台订单 ↔ 支付流水：先强编号（支付单号/平台订单号），再同日同实付且唯一兜底；人工归并保留。"""
    manual = [l for l in existing if not (l.get('confirmed_by') or '').startswith('rule:')]
    linked_orders = {l['order_id'] for l in manual}
    linked_flows = {l['flow_id'] for l in manual}
    if not orders:
        return list(manual), []
    by_ref = defaultdict(list)
    by_day_amt = defaultdict(list)
    for f in flows:
        if f['direction'] != '支出' or f.get('dup_of') or f['flow_id'] in linked_flows:
            continue
        for k in ('txn_ref', 'merchant_order_ref', 'platform_order_ref'):
            for ref in ref_variants(f.get(k, '')):
                by_ref[ref].append(f)
        by_day_amt[(day(f['occurred_at']), amt(f['amount']))].append(f)

    out = list(manual)
    queue = []
    by_order = {o['order_id']: o for o in orders}
    for rule in ('order_ref', 'order_day_amount'):
        edges, reverse = {}, defaultdict(set)
        for oid, o in sorted(by_order.items()):
            if oid in linked_orders:
                continue
            if rule == 'order_ref':
                matches = {f['flow_id']: f for k in ('payment_ref', 'platform_order_ref', 'parent_order_ref')
                           for ref in ref_variants(o.get(k, '')) for f in by_ref.get(ref, ())}
            else:
                matches = {}
                for f in by_day_amt.get((day(o['ordered_at']), amt(o['payable_amount'])), ()):
                    text = f'{f.get("counterparty","")} {f.get("description","")} {extract_effective_merchant(f)}'
                    merchant = o.get('merchant_norm', '')
                    if (o.get('platform') and o['platform'] in text) or (len(merchant) >= 2 and merchant in text):
                        matches[f['flow_id']] = f
            edges[oid] = {fid: f for fid, f in matches.items() if fid not in linked_flows}
            for fid in edges[oid]:
                reverse[fid].add(oid)
        for oid, hits in edges.items():
            if not hits:
                continue
            linked_orders.add(oid)
            linked_flows.update(hits)
            fid = next(iter(hits))
            buyer, holder = by_order[oid].get('buyer'), hits[fid].get('holder')
            if len(hits) != 1 or len(reverse[fid]) != 1 or (buyer and holder and buyer != holder):
                queue.append(dict(flow_id=oid, problem='订单候选不唯一或持有人不符', targets=sorted(hits)))
                continue
            out.append(dict(link_id=stable_id('OL', oid, fid), order_id=oid, item_id='', flow_id=fid,
                            role='订单', amount=by_order[oid]['payable_amount'],
                            basis='订单编号匹配' if rule == 'order_ref' else '同日同额同平台唯一',
                            rule=rule, confirmed_by='rule:'+rule, at=hits[fid]['occurred_at'], note=''))
    return out, queue


def run(flows: list[dict], links: list[dict], view: dict, accounts: list[dict], config: dict,
        *, decisions: list[dict] = ()) -> dict:
    """每次从原始观测与人工决定确定性重建自动关系，消除历史残留漂移。"""
    # 清空自动算出的dup_of与refund_of，保证规则升级后全量重算一致
    rejected_edges = {(d['subject_id'], d['value']) for d in decisions
                      if d.get('subject_type') == 'flow_link' and d.get('action') == 'reject'}
    for f in flows:
        f['dup_of'] = ''
        f['refund_of'] = ''
    manual = [l for l in links if not (l.get('confirmed_by') or '').startswith('rule:')]
    flows = sorted(flows, key=lambda f: f['flow_id'])
    facts = _flow_facts(flows)
    legs, queue = mark_funding_legs(flows, accounts, config, facts)
    refunds = mark_refunds(flows, facts)
    ctx = {'facts': facts, 'links': list(manual), 'queue': queue, 'owner': config.get('owner', '')}
    linked = {l['flow_id'] for l in manual}
    for rule in LINK_RULES:
        new = [l for l in rule(flows, view, linked, ctx)
               if (l['flow_id'], f'{l["target_home"]}:{l["target_kind"]}:{l["target_id"]}') not in rejected_edges]
        ctx['links'].extend(new)
        linked |= {l['flow_id'] for l in new}
        linked.update(fid for q in ctx['queue'] for fid in q['flow_id'].split(','))
    return {'links': ctx['links'], 'queue': ctx['queue'], 'refunds_marked': refunds, 'funding_legs': legs,
            'auto_links': len(ctx['links']) - len(manual), 'manual_links': len(manual)}


def ledger_payments_without_flow(view: dict, links: list[dict], flows: list[dict], accounts: list[dict],
                                 config: dict, *, sources=None, as_of=None) -> list[dict]:
    """台账有、流水没有：只看已导入账单覆盖到的账户和日期，其余算“未导入”，不报缺。"""
    from .accounts import resolve
    covered = defaultdict(set)
    for f in flows:
        if f['account_id']:
            covered[f['account_id']].add(day(f['occurred_at']))
    try:
        from .coverage import compute_coverage
    except ModuleNotFoundError as exc:
        if exc.name != __package__ + '.coverage':
            raise
        full_months = None
    else:
        cov = compute_coverage(accounts, sources if sources is not None else view.get('sources', []), flows, as_of=as_of)
        full_months = {aid: set(data['covered_months']) for aid, data in cov['accounts'].items()}
    linked = {(l['target_home'], l['target_id']) for l in links if l['target_kind'] == 'payment'}
    out = []
    for p in view['payments']:
        if (p['_home'], p['payment_id']) in linked:
            continue
        acc = resolve(p.get('method', ''), p['_payer'], accounts)
        days = covered.get(acc)
        d = day(p.get('date', ''))
        covered_date = (d[:7] in full_months.get(acc, ()) if full_months is not None
                        else days and min(days) <= d <= max(days))
        if d and covered_date:
            out.append({'payment_id': p['payment_id'], 'home': p['_home'], 'account_id': acc, 'date': p.get('date', ''),
                        'amount': p.get('amount', ''), 'payee': p.get('payee', '')})
    return out
def post_reimb_refunds(flows, links, items, claims=()):
    """保留原付款、退款及已交单证据，供经办人逐项处理。"""
    filed_serials = {c['学校单号'] for c in claims if c.get('学校单号') and c.get('学校状态')
                     and c.get('派生状态') not in {'已撤销', '已建草稿', '本地草案'}
                     and not any(w in c['学校状态'] for w in ('草稿', '撤销', '取消'))}
    claims_by_serial = {c['学校单号']: c for c in claims if c.get('学校单号')}
    local_claims = {k: c for c in claims for k in c.get('_keys', ()) if ':claim:' in k}
    evidence = defaultdict(set)
    for i in items:
        state = i.get('派生状态', '')
        if state in ('已撤销', '原单已撤销', '历史查重'):
            continue
        if (set(i.get('_serials', ())) & filed_serials or
                state in ('已到账', '部分到账', '已核减结清', '已报销（本地记录）', '已提交', '学校已付款', '审批中') or
                '已提交' in i.get('本地状态原文', '')):
            keys = i.get('_keys', ())
            records = [claims_by_serial.get(sn, {'学校单号': sn}) for sn in i.get('_serials', ())]
            records.extend(local_claims[k] for k in keys if k in local_claims)
            for k in keys:
                if k.count(':') >= 2:
                    for claim in records or [{}]:
                        serial = claim.get('学校单号') or claim.get('本地报销单') or i.get('本地报销单', '')
                        filed = claim.get('申请日期') or claim.get('req_date') or claim.get('提交日期') or i.get('提交日期', '')
                        paid = claim.get('学校付款日') or i.get('学校付款日', '')
                        evidence[k].add((serial, filed, paid))
    by_flow = defaultdict(set)
    for l in links:
        target = ':'.join(l[k] for k in ('target_home', 'target_kind', 'target_id'))
        if target in evidence:
            by_flow[l['flow_id']].add(target)
    issues = []
    for f in sorted(flows, key=lambda row: row['flow_id']):
        targets = by_flow.get(f.get('refund_of'))
        if not targets:
            continue
        refund_date = parse_time(day(f.get('occurred_at', '')))
        matched, unknown = set(), set()
        for target in targets:
            for serial, filed, paid in evidence[target]:
                date = parse_time(day(filed)) or parse_time(day(paid))
                if refund_date and date and refund_date > date:
                    matched.add(serial)
                elif not refund_date or not date or refund_date == date or not filed:
                    unknown.add(serial)
        if not matched and not unknown:
            continue
        problem = '已报后退款' if matched else '退款与申报先后待核'
        issues.append(dict(issue_id=stable_id('RF', f['flow_id'], f['refund_of']), flow_id=f['flow_id'],
                           refund_of=f['refund_of'], amount=f['amount'], currency=f.get('currency') or 'CNY',
                           problem=problem, serials=sorted(filter(None, matched | unknown)), targets=sorted(targets),
                           next_action='核对退款对应的报销金额并办理冲减或退回' if matched else '补齐退款与申报日期，核实先后'))
    return issues
