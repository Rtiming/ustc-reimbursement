"""流水处自检：编号唯一、引用存在、无自环/循环、金额有限与守恒、隐私（长数字）、原件存在及可选SHA复核。只读。"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from decimal import Decimal

from . import chain
from .link import compatible_refund
from .school import merge_observations
from .schema import DIRECTIONS, TABLES, fields, path as table_path
from .store import FlowError, load_config, money, read_csv, sha256_file

LONG_DIGITS = re.compile(r'(?<![\d.])\d{9,}(?![\d.])')
# 审计说明/依据列允许显式标注的发票号与单号（如“票26000000000000000001”），仍严禁裸卡号/账号/手机号
ALLOWED_DOC_REF = re.compile(r'(?:票|发票|发票号|单号|订单号)[：:\s]*\d{9,20}')
DOC_REF_OK_COLS = {
    ('flow_links', 'note'),
    ('decisions', 'why'),
    ('settlements', 'note'),
    ('flow_records', 'class_basis'),
    ('flow_records', 'category_basis'),
}
PRIVACY_FIELDS = {
    'accounts': ['aliases', 'note'],
    'flow_records': ['funding_text', 'counterparty', 'description', 'note', 'merchant_norm', 'class_basis', 'category_basis'],
    'flow_links': ['note'],
    'orders': ['merchant_norm', 'note'],
    'order_items': ['title', 'note'],
    'settlements': ['note'],
    'decisions': ['why'],
}


def _has_cycle(start: str, mapping: dict[str, str]) -> bool:
    seen = {start}
    cur = mapping.get(start, '')
    while cur:
        if cur in seen:
            return True
        seen.add(cur)
        cur = mapping.get(cur, '')
    return False


def allocation_errors(allocations, settlements, flows, school_claims=()):
    errors, seen = [], set()
    by_flow, by_share = defaultdict(Decimal), defaultdict(Decimal)
    limits = {}
    by_bill = defaultdict(Decimal)
    bill_limits = {}
    for row in [*settlements, *merge_observations(school_claims)]:
        total = chain.bill_limit(row)
        if total is not None:
            bill_limits[row.get('serial_no'), row.get('currency') or 'CNY'] = total
    for s in settlements:
        key = (s.get('serial_no'), s.get('payee'), s.get('currency') or 'CNY')
        if key[0]:
            limit = money(s.get('expected_amount'))
            if key in limits and limits[key] is not None and limit is not None and limits[key] != limit:
                errors.append(f'{key}：应收金额不一致')
            if key not in limits or limit is not None:
                limits[key] = limit
    for a in allocations:
        aid, fid, cur = a.get('allocation_id'), a.get('flow_id'), a.get('currency') or 'CNY'
        if not aid or aid in seen:
            errors.append(f'分配编号缺失或重复：{aid}')
        seen.add(aid)
        cash, cut = money(a.get('allocated_amount')), money(a.get('deduction_amount') or 0)
        if any(v is None or v < 0 or v != v.quantize(Decimal('.01')) for v in (cash, cut)):
            errors.append(f'{aid}：金额无效')
            continue
        if not fid and a.get('evidence_basis') != 'manual_confirmed':
            errors.append(f'{aid}：缺少银行流水或人工确认依据')
        if fid:
            if fid in flows and (flows[fid].get('dup_of') or flows[fid].get('direction') != '收入'):
                errors.append(f'{aid}：分配关联的流水不是独立收入')
            if fid in flows and flows[fid].get('revision_status') == 'conflict':
                errors.append(f'{aid}：分配关联的银行流水{fid}存在修订冲突，不能确认实收')
            if fid not in flows or (flows[fid].get('currency') or 'CNY') != cur:
                errors.append(f'{aid}：流水或币种不符')
            by_flow[fid, cur] += cash
        share = a.get('serial_no'), a.get('payee'), cur
        if share not in limits:
            errors.append(f'{aid}：没有对应收款人及币种的结算')
        if a.get('evidence_basis') == 'bank_exact' and limits.get(share) is None:
            errors.append(f'{aid}：收款人份额未知，不能认定精确到账')
        by_share[share] += cash + cut
        by_bill[share[0], cur] += cash + cut
    for key, amount in by_bill.items():
        if key in bill_limits and amount > bill_limits[key]:
            errors.append(f'{key}：分配与核减{amount}超过整单金额{bill_limits[key]}')
    for (fid, cur), amount in by_flow.items():
        if amount > (money(flows.get(fid, {}).get('amount')) or Decimal(0)):
            errors.append(f'{fid}：分配{amount} {cur}超过流水金额')
    for key, amount in by_share.items():
        if limits.get(key) is not None and amount > limits[key]:
            errors.append(f'{key}：分配与核减{amount}超过应收{limits[key]}')
    return errors


def _legacy_overlap(home, src, previous, flows, source_counts, declared):
    # v1 的来源没有逐行 source_refs；筛选存在期间重叠的同口径先导入来源后，
    # 必须以归档原件 SHA 校验与逐行重放全量重复（0新增、0待核）为准，杜绝缺失交易被误放行。
    scope = ('channel', 'holder', 'parser')
    start, end = src.get('period_start'), src.get('period_end')
    if src.get('source_kind') or not start or not end or not all(src.get(k) for k in scope):
        return False
    prior = [r for r in previous if r.get('status') == '已导入' and all(r.get(k) == src[k] for k in scope)
             and r.get('period_start') and r.get('period_end')
             and r['period_start'] <= end and start <= r['period_end']
             and source_counts[r['source_id']] > 0]
    if not prior:
        return False
    original = home / src.get('file', '')
    if not original.is_file() or not original.resolve().is_relative_to((home / '原件').resolve()):
        return False
    from .importer import import_file
    try:
        parsed = import_file(home, '', load_config(home), original, parser_name=src['parser'], holder=src['holder'])
    except (FlowError, OSError, ValueError):
        return False
    return (parsed['sha256'] == src.get('sha256') and parsed['rows'] == parsed['duplicate'] == declared
            and not parsed['new'] and not parsed['pending_review'])


def run(home, view: dict | None = None, *, verify_sha: bool = False) -> dict:
    errors, warnings = [], []
    tables = {name: read_csv(table_path(home, name)) for name in TABLES}
    for name, rows in tables.items():
        if rows:
            missing = set(fields(name)) - set(rows[0])
            if missing:
                warnings.append(f'{TABLES[name][0]}缺列{sorted(missing)}（按空值处理）')
    accounts = {a['account_id'] for a in tables['accounts']}
    for name, key in (('accounts', 'account_id'), ('flow_sources', 'source_id'), ('flow_records', 'flow_id'),
                      ('flow_links', 'link_id'), ('orders', 'order_id'), ('order_items', 'item_id'),
                      ('order_links', 'link_id'), ('decisions', 'decision_id'), ('settlements', 'settlement_id')):
        dup = [k for k, n in Counter(r[key] for r in tables[name]).items() if n > 1]
        if dup:
            errors.append(f'{TABLES[name][0]}编号重复：{dup[:5]}')
    for a in tables['accounts']:
        if a.get('tail4') and not re.fullmatch(r'\d{4}', a['tail4']):
            errors.append(f'{a["account_id"]}：tail4只能是4位数字')

    flows = {f['flow_id']: f for f in tables['flow_records']}
    sources = {s['source_id'] for s in tables['flow_sources']}
    source_locators = defaultdict(set)
    for flow in flows.values():
        refs = set()
        for ref in (flow.get('source_refs') or '').split(';'):
            if '@' in ref:
                sid, loc = ref.split('@', 1)
                refs.add(sid)
                source_locators[sid].add(loc or flow['flow_id'])
        sid0 = flow['source_id']
        refs.add(sid0)
        source_locators[sid0].add(flow.get('locator') or flow['flow_id'])
        for missing in refs - sources:
            errors.append(f'{flow["flow_id"]}：来源{missing}未登记')
    source_counts = Counter({sid: len(locs) for sid, locs in source_locators.items()})
    for index, src in enumerate(tables['flow_sources']):
        if src.get('status') != '已导入' or src.get('source_kind') == 'order_export' or src.get('kind') == '平台订单':
            continue
        declared = int(money(src.get('rows')) or 0)
        traced = source_counts[src['source_id']]
        if declared > 0 and traced < declared:
            if _legacy_overlap(home, src, tables['flow_sources'][:index], flows, source_counts, declared):
                warnings.append(f'{src["source_id"]}：历史重叠来源待重放补齐source_refs（重放核验0新增）')
                continue
            errors.append(f'{src["source_id"]}：已导入来源声明{declared}行，实际可追溯流水仅{traced}条')
    dup_map = {f['flow_id']: f['dup_of'] for f in tables['flow_records'] if f.get('dup_of')}
    refund_map = {f['flow_id']: f['refund_of'] for f in tables['flow_records'] if f.get('refund_of')}
    unknown_acc = Counter()
    for f in tables['flow_records']:
        if f['direction'] not in DIRECTIONS:
            errors.append(f'{f["flow_id"]}：方向“{f["direction"]}”无效')
        m = money(f['amount'])
        if m is None or m < 0:
            errors.append(f'{f["flow_id"]}：金额“{f["amount"]}”无法识别或为负')
        for key, ref_map in (('dup_of', dup_map), ('refund_of', refund_map)):
            target = f.get(key)
            if target:
                if target not in flows:
                    errors.append(f'{f["flow_id"]}：{key}指向不存在的流水')
                elif target == f['flow_id']:
                    errors.append(f'{f["flow_id"]}：{key}指向自身')
                elif _has_cycle(f['flow_id'], ref_map):
                    errors.append(f'{f["flow_id"]}：{key}存在循环引用')
        if f['account_id'] and f['account_id'] not in accounts:
            unknown_acc[f['account_id']] += 1
    for acc, n in unknown_acc.items():
        warnings.append(f'未登记账户{acc}：{n}条流水；登记到accounts.csv')

    # 退款累计不得大于原支出金额
    refunded_sum: dict[str, Decimal] = defaultdict(lambda: Decimal('0'))
    for f in tables['flow_records']:
        if f.get('refund_of') and f['refund_of'] in flows:
            if not compatible_refund(f, flows[f['refund_of']]):
                errors.append(f'{f["flow_id"]}：退款与原付款持有人或币种不符')
            refunded_sum[f['refund_of']] += money(f['amount']) or Decimal('0')
    for orig_id, rsum in refunded_sum.items():
        orig_amt = money(flows[orig_id]['amount'])
        if orig_amt is not None and rsum > orig_amt:
            errors.append(f'{orig_id}：关联退款合计{rsum}超过原支出{orig_amt}')

    # 订单与行项守恒检查
    orders = {o['order_id']: o for o in tables['orders']}
    items_by_order: dict[str, list[dict]] = defaultdict(list)
    for it in tables['order_items']:
        if it['order_id'] not in orders:
            errors.append(f'{it["item_id"]}：所属订单{it["order_id"]}不存在')
        else:
            items_by_order[it['order_id']].append(it)
    for oid, o in orders.items():
        pay = money(o.get('payable_amount'))
        its = items_by_order.get(oid, [])
        if pay is not None and its:
            sum_net = sum((money(i.get('net_amount')) or Decimal('0')) for i in its)
            if sum_net != pay:
                errors.append(f'{oid}：行项净额合计{sum_net}与订单实付{pay}不一致')
    for ol in tables['order_links']:
        if ol['order_id'] not in orders:
            errors.append(f'{ol["link_id"]}：订单{ol["order_id"]}不存在')
        if ol['flow_id'] not in flows:
            errors.append(f'{ol["link_id"]}：流水{ol["flow_id"]}不存在')

    # 结算表引用检查
    for s in tables['settlements']:
        for fid in (s.get('flow_id') or '').split(';'):
            if fid and fid not in flows:
                errors.append(f'{s["settlement_id"]}：到账流水{fid}不存在')

    errors.extend(allocation_errors(tables.get('settlement_allocations', []), tables['settlements'], flows, tables['school_claims']))

    # 隐私检查：禁止9位以上卡号/账号/手机号进入自由文本列
    for table, cols in PRIVACY_FIELDS.items():
        for row in tables[table]:
            for col in cols:
                val = row.get(col, '')
                if (table, col) in DOC_REF_OK_COLS and val:
                    val = ALLOWED_DOC_REF.sub('', val)
                if LONG_DIGITS.search(val):
                    errors.append(f'{TABLES[table][0]}的{col}含9位以上数字串（卡号、账号只留末四位）：'
                                  f'{row.get("account_id") or row.get("flow_id") or row.get("order_id") or row.get("settlement_id") or row.get("decision_id")}')

    per_flow = Counter(l['flow_id'] for l in tables['flow_links'])
    for l in tables['flow_links']:
        if l['flow_id'] not in flows:
            errors.append(f'{l["link_id"]}：流水{l["flow_id"]}不存在')
        if per_flow[l['flow_id']] > 1:
            warnings.append(f'流水{l["flow_id"]}归到了{per_flow[l["flow_id"]]}处台账')

    if view is not None:
        if view['payments'] and (view['ai_expenses'] or view['draft_expenses']):
            normalized = dict.fromkeys(('invoices', 'invoice_payments', 'claims', 'claim_items'), [])
            normalized.update(view)
            ix = chain.Index(normalized, [], [], [], [], [], {})
            items = chain.build_items(ix, {})
            errors.extend(sorted({problem for item in items for problem in item.get('_payment_overages', [])}))
        homes = defaultdict(set)
        for inv in view.get('invoices', []):
            if inv.get('invoice_no'):
                homes[inv['invoice_no']].add(inv['_home'])
        warnings.extend(f'{no}：发票跨存放处重复 {sorted(locations)}'
                        for no, locations in homes.items() if len(locations) > 1)
        targets = {('payment', p['_home'], p['payment_id']) for p in view['payments']}
        targets |= {('ai_expense', e['_home'], e['expense_id']) for e in view['ai_expenses']}
        targets |= {('draft_expense', d['_home'], d['expense_id']) for d in view['draft_expenses']}
        targets |= {('ai_recharge', r['_home'], r['_id']) for r in view.get('ai_recharges', [])}
        for l in tables['flow_links']:
            if (l['target_kind'], l['target_home'], l['target_id']) not in targets:
                errors.append(f'{l["link_id"]}：台账里没有{l["target_kind"]} {l["target_home"]}:{l["target_id"]}')
        paid, explained = defaultdict(lambda: Decimal('0')), set()
        for l in tables['flow_links']:
            if l['target_kind'] == 'payment' and l['role'] == '支付记录':
                paid[(l['target_home'], l['target_id'])] += money(l['amount']) or Decimal('0')
                if '立减' in l.get('note', ''):
                    explained.add((l['target_home'], l['target_id']))
        for p in view['payments']:
            got = paid.get((p['_home'], p['payment_id']))
            if (p['_home'], p['payment_id']) in explained:
                continue
            if got and p['_amount'] is not None and got != p['_amount']:
                warnings.append(f'{p["payment_id"]}：流水合计{got}，台账{p["_amount"]}')

    for s in tables['flow_sources']:
        if s.get('file'):
            p = home / s['file']
            if not p.is_file():
                errors.append(f'来源{s["source_id"]}的原件不见了：{s["file"]}')
            elif p.stat().st_mode & 0o222:
                warnings.append(f'来源{s["source_id"]}归档原件仍有可写权限位')
            if p.is_file() and verify_sha and s.get('sha256') and sha256_file(p) != s['sha256']:
                errors.append(f'来源{s["source_id"]}的原件SHA-256不符：{s["file"]}')

    return {'ok': not errors, 'errors': errors, 'warnings': warnings,
            'counts': {name: len(rows) for name, rows in tables.items()}}
