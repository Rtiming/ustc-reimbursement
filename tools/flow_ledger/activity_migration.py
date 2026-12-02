"""Activity ledger migration and evidence-based, read-only reconciliation."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from contextlib import contextmanager, nullcontext
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .link import ref_variants
from .store import BEIJING, FlowError, money, norm_ref, now, read_csv, write_csv, write_text


# Column order matches lab_ledger CSVs. Preserve additional existing columns.
TABLE_COLUMNS = {
    'funds': 'fund_id,name,finance_code,teaching_code,leader,supervisor,total_budget,budget_breakdown,status,source',
    'claims': 'claim_id,fund_id,form_no,application_date,summary,amount,status,status_basis,budget_snapshot,claim_pdf,notes',
    'claim_items': 'claim_id,seq,invoice_no,amount,relation_status,evidence_source,note',
    'invoices': 'invoice_id,invoice_no,seller,item,amount,category,source_file,source_status,current_status,current_claim_id,previous_claim_id,original_path,note',
    'payments': 'payment_id,payer,payee,date,amount,method,transaction_ref,evidence,status,note,payer_person_id,reimburse_amount',
    'invoice_payments': 'payment_id,invoice_no,amount,allocation_status,note',
    'draft_expenses': 'expense_id,draft_claim_id,date,description,amount,payment_id,invoice_status,order_evidence,status',
    'attachments': 'attachment_id,claim_id,invoice_no,type,role,path,sha256,bytes,status',
    'attachment_links': 'attachment_id,entity_type,entity_id,invoice_no,role,note',
    'audit_events': 'event_id,event_time,entity_type,entity_id,event,actor,evidence,note',
}
SCOPES = {'advance': '待报销', 'self_paid': '自付不报', 'corporate': '对公采购',
          'pending': '待核', 'conditional': '条件待证', 'received': '历史已到账'}


def _amount(value):
    result = money(value)
    if result is None or result < 0 or result != result.quantize(Decimal('.01')):
        raise FlowError('金额须为非负、精确到分的数值')
    return result.quantize(Decimal('.01'))


def _business_time(value):
    text = str(value).strip()
    if len(text) > 10:
        # Normalize basic UTC offsets and fractional seconds for Python 3.10.
        clock = re.sub(r'([+-])(\d{2}):?(\d{2})?$', lambda m: f'{m[1]}{m[2]}:{m[3] or "00"}',
                       text[10:].replace('Z', '+00:00'))
        clock = re.sub(r'[.,](\d+)', lambda m: '.' + m[1][:6].ljust(6, '0'), clock)
        text = text[:10] + clock
    stamp = datetime.fromisoformat(text)
    return stamp.astimezone(BEIJING) if stamp.tzinfo else stamp.replace(tzinfo=BEIJING)


def _day(value):
    return _business_time(value).date().isoformat()


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


@contextmanager
def _writer(target):
    """OS releases the advisory lock even if the writer is interrupted."""
    target.mkdir(parents=True, exist_ok=True)
    with (target / '.activity-migration.lock').open('a+b') as lock:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _headers(target):
    headers = {}
    for table, columns in TABLE_COLUMNS.items():
        path = target / (table + '.csv')
        fields = columns.split(',')
        if path.exists():
            with path.open(encoding='utf-8-sig', newline='') as f:
                header = next(csv.reader(f), [])
            if len(set(header)) != len(header) or not set(fields).issubset(header):
                raise FlowError(f'既有表结构不兼容：{table}')
            fields = header
        headers[table] = fields
    return headers


def _initialize(target, headers, apply):
    missing = [table for table in headers if not (target / (table + '.csv')).exists()]
    if apply:
        for table in missing:
            write_csv(target / (table + '.csv'), headers[table], [])
    return {'created' if apply else 'planned': missing, 'applied': bool(apply and missing)}


def init_activity_ledger(target_dir, *, apply=False):
    target = Path(target_dir)
    with _writer(target) if apply else nullcontext():
        return _initialize(target, _headers(target), apply)


def _foreign_ids(homes, target):
    """Index local AI and the caller's peer ledgers. IDs alone never merge homes."""
    conflicts = defaultdict(set)
    for name, path in [('activity', target), *homes.items()]:
        base = Path(path)
        if not base.is_dir() and base != target:
            raise FlowError(f'其他台账目录不可读：{name}')
        for table in ('ai_expenses', 'payments', 'draft_expenses'):
            if base.resolve() == target.resolve() and table != 'ai_expenses':
                continue
            for row in read_csv(base / (table + '.csv')):
                keys = [row.get(k, '') for k in ('expense_id', 'payment_id', 'txn_ref', 'transaction_ref', 'order_ref')]
                keys.extend((row.get('payment_ids') or '').split(';'))
                for key in filter(None, keys):
                    conflicts[norm_ref(key)].add(f'{name}/{table}')
    return conflicts


def migrate_batch(batch_spec, target_dir, *, apply=False):
    """Input: batch_id, declared_total, items and optional other_homes (name -> ledger directory).

    Each item has expense_id, date, description, amount, scope. Paid items may carry
    payment_id, payer, payee, transaction_ref and evidence. Conditional items never
    generate payment records. Source data remains immutable after a batch is applied.
    """
    target = Path(target_dir)
    batch = batch_spec.get('batch_id')
    if not isinstance(batch, str) or not batch.strip() or not batch_spec.get('items'):
        raise FlowError('需要 batch_id 和非空 items')
    if apply and not (target / '.activity-migration.lock').exists():
        preview = migrate_batch(batch_spec, target)
        if preview['errors']:
            raise FlowError('；'.join(preview['errors']))
    with _writer(target) if apply else nullcontext():
        headers = _headers(target)
        foreign = _foreign_ids(batch_spec.get('other_homes', {}), target)
        declared = _amount(batch_spec['declared_total'])
        digest = _digest({k: v for k, v in batch_spec.items() if k != 'other_homes'})
        event_id = 'activity-' + _digest(batch)[:24]
        tables = {k: read_csv(target / (k + '.csv')) for k in ('draft_expenses', 'payments', 'audit_events')}
        prior = [r for r in tables['audit_events'] if r['event_id'] == event_id]
        errors, details = [], []
        if prior and (len(prior) != 1 or prior[0]['note'].split(' ', 1)[0] != digest):
            errors.append('同批次标识存在不同内容')
        pending = target / '.activity-migration.pending'
        resuming = pending.exists() and pending.read_text().strip() == digest
        if pending.exists() and not resuming:
            errors.append('另一迁移批次等待恢复')
        additions = defaultdict(list)
        existing = {t: defaultdict(list) for t in tables}
        for table, rows in tables.items():
            key = TABLE_COLUMNS[table].split(',')[0]
            for row in rows:
                existing[table][row[key]].append(row)
        refs = {norm_ref(r['transaction_ref']): r['payment_id'] for r in tables['payments'] if r.get('transaction_ref')}
        previous_orders = {}
        for event in tables['audit_events']:
            if event.get('event') == 'activity_migrate':
                for entry in json.loads(event['note'].split(' ', 1)[1]):
                    if entry.get('order_ref'):
                        previous_orders[norm_ref(entry['order_ref'])] = event['entity_id']
        seen = set()
        total = Decimal('0.00')
        skipped = 0
        upgraded = 0
        for item in batch_spec['items']:
            eid = item['expense_id']
            scope = item['scope']
            if scope not in SCOPES or not eid or not item.get('description'):
                raise FlowError('无效 scope、expense_id 或 description')
            amount = _amount(item['amount'])
            item_total = _amount(item.get('declared_amount', amount))
            if item_total != amount:
                errors.append(f'{eid} 实付与逐笔声明金额不平')
            total += amount
            day = _day(item['date'])
            pid = item.get('payment_id') or ('PAY-' + eid)
            ref = item.get('transaction_ref', '')
            for key in {norm_ref(k) for k in (eid, pid, ref, item.get('order_ref', '')) if k}:
                if key in seen or key in foreign or (key in previous_orders and previous_orders[key] != batch):
                    errors.append(f'{eid} 标识冲突 {key}：{sorted(foreign.get(key, []))}')
                seen.add(key)
            if norm_ref(ref) in refs and refs[norm_ref(ref)] != pid:
                errors.append(f'{eid} 流水号已被其他付款使用')
            draft_status = SCOPES[scope] if scope == 'advance' else f'[scope:{scope}] {SCOPES[scope]}'
            draft = dict(expense_id=eid, date=day, amount=str(amount), description=item['description'],
                         payment_id=pid if scope != 'conditional' else '', status=draft_status,
                         order_evidence=item.get('evidence', ''))
            planned = [('draft_expenses', eid, draft)]
            if scope != 'conditional':
                payment = dict(payment_id=pid, note=batch, date=day, amount=str(amount), payer=item.get('payer', ''),
                               payee=item.get('payee', ''), transaction_ref=ref, status=SCOPES[scope],
                               evidence=item.get('evidence', ''), reimburse_amount=str(amount) if scope in ('advance', 'pending') else '0.00')
                planned.append(('payments', pid, payment))
            details.append(dict(expense_id=eid, scope=scope, amount=str(amount), declared_amount=str(item_total),
                                order_ref=item.get('order_ref', ''), status=SCOPES[scope]))
            for table, key, new in planned:
                old = existing[table][key]
                if not old:
                    additions[table].append(new)
                elif (prior or resuming) and len(old) == 1 and all(old[0].get(k) == v for k, v in new.items()):
                    skipped += 1
                elif (prior or resuming) and len(old) == 1 and table == 'draft_expenses' and all(
                        old[0].get(k) == v for k, v in dict(new, status=SCOPES[scope]).items()):
                    # Same verified batch produced by the previous migration format.
                    old[0]['status'] = draft_status
                    upgraded += 1
                else:
                    errors.append(f'{table} 已存在冲突 ID {key}')
        if total != declared:
            errors.append(f'明细 {total} 与声明 {declared} 不平')
        count = sum(map(len, additions.values()))
        if prior and count:
            errors.append('已完成批次的行缺失')
        report = dict(batch_id=batch, declared_total=str(declared), total=str(total), items=details,
                      added=count, skipped=skipped, upgraded=upgraded, errors=errors, applied=False)
        if apply and errors:
            raise FlowError('；'.join(errors))
        if apply and upgraded:
            write_csv(target / 'draft_expenses.csv', headers['draft_expenses'], tables['draft_expenses'])
            report['applied'] = True
        if apply and not prior:
            write_text(pending, digest)
            _initialize(target, headers, True)
            additions['audit_events'].append(dict(event_id=event_id, event_time=now(), entity_type='batch',
                                                  entity_id=batch, event='activity_migrate', actor='activity_migration',
                                                  evidence=batch_spec.get('source', ''),
                                                  note=digest + ' ' + json.dumps(details, ensure_ascii=False)))
            for table, rows in additions.items():
                write_csv(target / (table + '.csv'), headers[table], tables[table] + rows)
            report['applied'] = True
        if apply and pending.exists():
            pending.unlink()
        return report


def reproduce_advance_snapshot(snapshot_input, *, as_of='2026-11-26'):
    """Replay dated expense versions and receipt events known by the cutoff.

    items: expense_id, date, amount, scope, optional observed_at and received_date.
    receipts: expense_id, date, amount, optional observed_at (partial receipts allowed).
    """
    cutoff = _day(as_of)
    versions = {}
    for item in snapshot_input['items']:
        day = _day(item['date'])
        stamp = _business_time(item.get('observed_at') or item['date'])
        if max(day, stamp.date().isoformat()) > cutoff:
            continue
        key = item['expense_id']
        if (key, stamp) in versions and versions[key, stamp] != item:
            raise FlowError('同一费用同一时间存在冲突版本')
        versions[key, stamp] = item
    latest = {}
    for (eid, stamp), row in sorted(versions.items()):
        latest[eid] = row
    receipts = Counter()
    for row in snapshot_input.get('receipts', []):
        if max(_day(row['date']), _day(row.get('observed_at') or row['date'])) <= cutoff:
            receipts[row['expense_id']] += _amount(row['amount'])
    if receipts.keys() - latest.keys():
        raise FlowError('到账记录未关联截点内的垫款')
    totals = dict.fromkeys(SCOPES, Decimal('0.00'))
    for eid, row in latest.items():
        scope, value = row['scope'], _amount(row['amount'])
        received = receipts[eid]
        if row.get('received_date') and _day(row['received_date']) <= cutoff and not received:
            received = value
        if received > value or (received and scope not in ('advance', 'pending')):
            raise FlowError('到账金额与垫款范围冲突')
        if scope not in SCOPES:
            raise FlowError(f'未知垫款类别：{scope}')
        totals[scope] += value - received
        totals['received'] += received
    tracked = totals['advance'] + totals['pending']
    return dict(as_of=cutoff, actual_advance=str(tracked + totals['self_paid']), tracked_advance=str(tracked),
                self_paid=str(totals['self_paid']), pending=str(totals['pending']), conditional=str(totals['conditional']),
                corporate=str(totals['corporate']), historical_received=str(totals['received']))


def _proposal(home, eid, refs, before, after, level, reason, *, eligible=False):
    proposal = dict(target_home=home, expense_id=eid, source_refs=sorted(set(filter(None, refs))),
                    before=before, after=after, evidence_basis=level, reason=reason, eligible=eligible,
                    action='核对后按 request_id 写回' if eligible else '逐笔核对原证')
    proposal['request_id'] = 'ai-flow-' + _digest(proposal)[:24]
    return proposal


def _refs(row, columns):
    return set().union(*(ref_variants(row.get(k, '')) for k in columns))


def _flow_conflicts(expenses, flows, links):
    by_ref = defaultdict(set)
    by_id = {}
    for row in expenses:
        key = (row.get('_home', ''), row['expense_id'])
        by_id[key] = row
        for ref in _refs(row, ('txn_ref', 'order_ref')):
            by_ref[ref].add(key)
    linked = defaultdict(set)
    link_amounts = defaultdict(set)
    registered = set()
    for link in links:
        registered.add(link['flow_id'])
        if link.get('target_kind') == 'ai_expense':
            target = (link['target_home'], link['target_id'])
            linked[link['flow_id']].add(target)
            if link.get('amount'):
                link_amounts[link['flow_id'], target].add(link['amount'])
    alerts = []
    known_ids = {f['flow_id'] for f in flows}
    for fid in linked.keys() - known_ids:
        for home, eid in sorted(linked[fid]):
            alerts.append(_proposal(home, eid, [fid], {}, {}, 'flow_link', '关联付款流水不存在'))
    for flow in flows:
        fid = flow['flow_id']
        refs = _refs(flow, ('txn_ref', 'bank_ref', 'merchant_order_ref', 'platform_order_ref'))
        keys = set(linked[fid])
        if flow.get('direction') == '支出' and not flow.get('dup_of'):
            keys.update(set().union(*(by_ref[r] for r in refs)))
        if not keys and fid not in registered and refs and flow.get('direction') == '支出' and (
                flow.get('spend_category') == '科研与AI' or any(r.startswith('GPA.') for r in refs)):
            keys.add(('', ''))
        for key in sorted(keys):
            row = by_id.get(key, {})
            before = dict(payer=row.get('payer', ''), paid=row.get('paid', ''))
            observed = dict(payer=flow.get('holder', ''), paid=flow.get('amount', ''))
            problems = []
            if link_amounts[fid, key] and any(money(v) != money(before['paid']) for v in link_amounts[fid, key]):
                observed['link_amounts'] = sorted(link_amounts[fid, key])
                problems.append('付款关联金额不符')
            if len(keys) > 1:
                problems.append('同号关联多笔费用')
            if money(before['paid']) is not None and money(before['paid']) != money(observed['paid']):
                problems.append('金额不符')
            if all((before['payer'], observed['payer'])) and before['payer'] != observed['payer']:
                problems.append('付款人不符')
            if flow.get('revision_status') == 'conflict':
                problems.append('流水修订冲突')
            if not row:
                problems.append('流水未登记到 AI 台账')
            elif key not in linked[fid] and fid not in registered:
                problems.append('同号流水未关联')
            if problems:
                alerts.append(_proposal(*key, [fid, *refs], before, observed, 'flow_link' if key in linked[fid]
                                        else 'strong_ref', '、'.join(problems)))
    return alerts


def build_ai_reconcile_proposals(state, *, as_of=None):
    """Only a unique known payee's entire, confirmed share can be written to one expense."""
    cutoff = _day(as_of) if as_of else None

    def visible(row, *dates):
        return not cutoff or all(_day(row[k]) <= cutoff for k in dates if row.get(k))

    expenses = state.get('view', state).get('ai_expenses', [])
    flows = [f for f in state.get('flows', state.get('flow_records', [])) if visible(f, 'occurred_at')]
    links = [l for l in state.get('links', state.get('flow_links', [])) if visible(l, 'at')]
    proposals = _flow_conflicts(expenses, flows, links)
    blocked = {(p['target_home'], p['expense_id']) for p in proposals}
    by_serial = defaultdict(list)
    allocations = defaultdict(list)
    allocated_by_flow = Counter()
    allocated_by_target = Counter()
    flow_by_id = {f['flow_id']: f for f in flows}
    flow_counts = Counter(f['flow_id'] for f in flows)
    allocation_counts = Counter(a.get('allocation_id') for a in state.get('settlement_allocations', [])
                                if visible(a, 'at'))
    for s in state.get('settlements', []):
        if visible(s, 'received_at', 'school_observed_at'):
            by_serial[s.get('serial_no')].append(s)
    for a in state.get('settlement_allocations', []):
        if visible(a, 'at'):
            allocations[a['serial_no'], a['payee']].append(a)
            amount = _amount(a['allocated_amount'] or '0')
            allocated_by_flow[a['flow_id'], a.get('currency')] += amount
            allocated_by_target[a['serial_no'], a['payee'], a['flow_id'], a.get('currency')] += amount
    # Old settlements have no allocation rows. A multi-flow legacy settlement
    # claims the full receipts; a single-flow one declares its amount directly.
    for serial, settlements in by_serial.items():
        for settlement in settlements:
            fids = set(filter(None, (settlement.get('flow_id') or '').split(';')))
            payee = settlement.get('payee')
            for fid in fids:
                flow = flow_by_id.get(fid, {})
                currency = flow.get('currency')
                key = (serial, payee, fid, currency)
                if len(fids) == 1:
                    # Cover any declaration above the allocated share too, so a
                    # contradictory allocation cannot free money for another bill.
                    declared = _amount(settlement.get('received_amount') or '0')
                    allocated_by_flow[fid, currency] += max(0, declared - allocated_by_target.pop(key, 0))
                elif key not in allocated_by_target:
                    allocated_by_flow[fid, currency] += _amount(flow.get('amount') or '0')
    records = []
    counts = Counter()
    for row in expenses:
        claims = row.get('_claims')
        if claims is None:
            claims = json.loads(row.get('finance_claims') or '{}')
        if not isinstance(claims, dict) or any(not isinstance(c, dict) for c in claims.values()):
            raise FlowError(f"{row['expense_id']} 的 finance_claims 格式无效")
        active = {s: c for s, c in claims.items() if c.get('stage') != 'canceled' and visible(c, 'observed_on')}
        records.append((row, active))
        counts.update((s, c.get('payee') or row.get('payee', '')) for s, c in active.items())
    for row, active in records:
        home, eid = row.get('_home', ''), row['expense_id']
        for serial, claim in active.items():
            payee = claim.get('payee') or row.get('payee', '')
            all_rows = by_serial[serial]
            candidates = [s for s in all_rows if s.get('payee') == payee]
            if not all_rows:
                if money(claim.get('received')) or len(active) == 1 and money(row.get('received')):
                    proposals.append(_proposal(home, eid, [serial], {'received': row.get('received', ''),
                                               'claim_received': claim.get('received', '')}, {}, 'pending',
                                               '已登记到账未找到对应单号的结算记录'))
                continue
            if not payee or len(candidates) != 1:
                proposals.append(_proposal(home, eid, [serial], {'payee': payee},
                                           {'settlement_payees': sorted({s.get('payee', '') for s in all_rows})},
                                           'pending', '收款人或分配份额未确认'))
                continue
            s = candidates[0]
            allocs = allocations[serial, payee]
            received = money(s.get('received_amount'))
            level = s.get('evidence_level') or ('bank_exact' if s.get('basis') == '银行入账（凭证号）' else
                                                s.get('basis') or 'pending')
            refs = [serial, s.get('settlement_id'), s.get('source'), *(s.get('flow_id') or '').split(';')]
            observed = _day(s['received_at']) if s.get('received_at') else ''
            reasons = []
            if level == 'bank_share_pending':
                reasons.append('多人单个人份额待人工核定')
            if claim.get('stage') not in ('submitted', 'partial_paid', 'paid'):
                reasons.append('该单据尚无提交回执')
            if s.get('allocation_ids') and set(s['allocation_ids'].split(';')) != {a.get('allocation_id') for a in allocs}:
                reasons.append('分配编号与结算不匹配')
            expected = money(s.get('expected_amount'))
            approved = money(claim.get('amount'))
            if allocs:
                allocated = sum(_amount(a['allocated_amount'] or '0') for a in allocs)
                if received is not None and received != allocated:
                    reasons.append('结算与分配合计不一致')
                received = allocated
                if expected is not None and allocated + sum(_amount(a.get('deduction_amount') or '0')
                                                            for a in allocs) > expected:
                    reasons.append('到账与核减合计超出应收')
                for a in allocs:
                    refs.extend((a.get('allocation_id'), a.get('source'), a.get('flow_id')))
                    if (not a.get('allocation_id') or allocation_counts[a['allocation_id']] != 1 or
                            a.get('evidence_basis') not in ('bank_exact', 'bank_partial', 'manual_confirmed')):
                        reasons.append('分配依据或唯一性待核')
                    if a.get('currency') != 'CNY':
                        reasons.append('分配币种缺失或不符')
            if (len(active) != 1 or counts[serial, payee] != 1 or counts[serial, ''] or approved is None or approved != expected
                    or (received is not None and received > approved) or len(all_rows) > 1 and not allocs):
                reasons.append('费用与单据收款份额未唯一核定')
            if level not in ('bank_exact', 'manual_confirmed') or not observed or not (s.get('flow_id') or s.get('source')):
                reasons.append('到账依据或入账日期待核')
            fids = set(filter(None, (s.get('flow_id') or '').split(';')))
            if allocs and {a['flow_id'] for a in allocs if a.get('flow_id')} != fids:
                reasons.append('结算与分配引用的流水不一致')
            if fids and all(fid in flow_by_id for fid in fids) and not allocs:
                if sum(money(flow_by_id[fid].get('amount')) or 0 for fid in fids) != received:
                    reasons.append('到账流水金额不符')
            referenced = fids | {a['flow_id'] for a in allocs if a['flow_id']}
            if not referenced and level == 'bank_exact':
                reasons.append('银行结算缺失流水编号')
            for fid in sorted(referenced):
                if flow_counts[fid] != 1:
                    reasons.append(f'{fid} 银行流水不存在或编号不唯一')
                    continue
                flow = flow_by_id[fid]
                if flow.get('direction') != '收入':
                    reasons.append(f'{fid} 流水方向非收入')
                if flow.get('holder') != payee:
                    reasons.append(f'{fid} 流水收款人缺失或冲突')
                if flow.get('currency') != 'CNY':
                    reasons.append(f'{fid} 流水币种缺失或冲突')
                if flow.get('revision_status') == 'conflict' or flow.get('dup_of'):
                    reasons.append(f'{fid} 流水修订冲突或重复')
                actual = money(flow.get('amount'))
                if actual is None or actual <= 0:
                    reasons.append(f'{fid} 流水实收金额无效')
                elif allocated_by_flow[fid, flow.get('currency')] > actual:
                    reasons.append(f'{fid} 跨单重复占用冲突，总声明超出流水实收金额')
            if received is None or received <= 0:
                if (referenced or level in ('bank_share_pending', 'bank_exact') or
                        money(row.get('received')) and len(active) == 1):
                    proposals.append(_proposal(home, eid, refs, {'received': row.get('received', '')},
                                               {'received': ''}, level, '；'.join(reasons) or '已登记到账缺该收款人的结算证据'))
                continue
            if (home, eid) in blocked or (row.get('payee') and payee != row['payee']):
                reasons.append('关联流水或收款人冲突')
            if any((money(v) or Decimal('0')) > received for v in (claim.get('received'), row.get('received'))):
                reasons.append('已确认到账金额更高')
            before = {'payee': payee, 'approved': str(approved or ''), 'stage': claim.get('stage', ''),
                      'received': row.get('received', ''), 'received_date': row.get('received_date', ''),
                      'claim_received': claim.get('received', ''), 'claim_received_date': claim.get('received_date', '')}
            after = dict(received=str(_amount(received)), received_date=observed)
            different = (any(money(before[k]) != received for k in ('received', 'claim_received')) or
                         any(before[k] != observed for k in ('received_date', 'claim_received_date')))
            if different or reasons:
                proposal = _proposal(home, eid, refs, before, after, level, '；'.join(reasons) or '到账金额或日期不符',
                                     eligible=not reasons)
                proposal['serial_no'] = serial
                if proposal['eligible']:
                    proposal['evidence_sha256'] = _digest(dict(
                        settlement=s, allocations=sorted(allocs, key=lambda a: a['allocation_id']),
                        flow_records=[flow_by_id[fid] for fid in sorted(referenced)]))
                proposals.append(proposal)
    return {'as_of': cutoff, 'proposals': proposals, 'count': len(proposals)}
