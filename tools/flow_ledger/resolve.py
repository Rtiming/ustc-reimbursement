"""人工核对结论：把核实后的流水归并、财务分类、消费类目覆写与拒绝决策写进流水处；refresh保留不动。

原则：
  - 人工归并（`link-add`）记 `confirmed_by=manual:<device>`，refresh跳过自动覆盖；
  - 人工财务分类（`mark`）写 `class_basis=人工：<依据>`，refresh保留；
  - 人工消费类目（`categorize`）写 `category_basis=人工：<依据>`，refresh保留；
  - 删除归并同时在`decisions.csv`登记`reject`，防止下次refresh按自动规则立刻复生；
  - 每笔操作都必须写依据，默认预览，加 `--apply` 才落盘并写审计。
"""
from __future__ import annotations

from contextlib import contextmanager
from . import store
from .schema import MANUAL_CLASSES, fields, path as table_path
from .store import FlowError, audit, now, read_csv, stable_id, write_csv

MANUAL_PREFIX = '人工'
TARGET_KINDS = ('payment', 'ai_expense', 'draft_expense', 'ai_recharge')


def ledger_targets(view: dict) -> set[tuple[str, str, str]]:
    targets = {('payment', p['_home'], p['payment_id']) for p in view['payments']}
    targets |= {('ai_expense', e['_home'], e['expense_id']) for e in view['ai_expenses']}
    targets |= {('draft_expense', d['_home'], d['expense_id']) for d in view['draft_expenses']}
    targets |= {('ai_recharge', r['_home'], r['_id']) for r in view.get('ai_recharges', [])}
    return targets


def parse_target(text: str) -> tuple[str, str, str]:
    """`lab:payment:PAY-…` → (kind, home, id)。"""
    parts = (text or '').split(':', 2)
    if len(parts) != 3 or parts[1] not in TARGET_KINDS or not parts[0] or not parts[2]:
        raise FlowError(f'目标写成 存放处:类型:编号，类型为{"/".join(TARGET_KINDS)}：{text}')
    return parts[1], parts[0], parts[2]


def _need_why(why: str) -> str:
    why = (why or '').strip()
    if len(why) < 4:
        raise FlowError('要写依据（看过哪张凭证、哪段聊天、哪行台账）')
    return why


@contextmanager
def _manual_tables(home, table):
    changed = [table_path(home, table).name, table_path(home, 'decisions').name, 'audit_events.csv']
    with store.staging(home) as stage:
        for rel in changed:
            if (home / rel).is_file():
                store.link_copy(home / rel, stage / rel)
        yield stage
        store.commit_staged(home, stage, [rel for rel in changed if (stage / rel).exists()])


def _append_decision(home, device: str, subject_type: str, subject_id: str, field: str, action: str,
                     value: str, why: str) -> dict:
    rows = read_csv(table_path(home, 'decisions'), fields('decisions'))
    stamp = now()
    row = {
        'decision_id': stable_id('DEC', subject_type, subject_id, field, action, value, stamp),
        'subject_type': subject_type, 'subject_id': subject_id, 'field': field,
        'action': action, 'value': value, 'why': why, 'actor': device, 'at': stamp,
    }
    rows.append(row)
    write_csv(table_path(home, 'decisions'), fields('decisions'), rows)
    return row


def link_add(home, device: str, view: dict, flow_id: str, target: str, why: str, *, role: str = '支付记录',
             replace: bool = False, apply: bool = False) -> dict:
    why = _need_why(why)
    kind, target_home, target_id = parse_target(target)
    targets = ledger_targets(view)
    if (kind, target_home, target_id) not in targets:
        raise FlowError(f'台账里没有{kind} {target_home}:{target_id}')
    flows = {f['flow_id']: f for f in read_csv(table_path(home, 'flow_records'), fields('flow_records'))}
    if flow_id not in flows:
        raise FlowError(f'没有这条流水：{flow_id}')
    links = read_csv(table_path(home, 'flow_links'), fields('flow_links'))
    mine = [l for l in links if l['flow_id'] == flow_id and (l.get('confirmed_by') or '').startswith(MANUAL_PREFIX)]
    if mine and not replace:
        raise FlowError(f'{flow_id}已有人工归并{mine[0]["target_home"]}:{mine[0]["target_id"]}；改用--replace')
    flow = flows[flow_id]
    row = {'link_id': stable_id('LK', flow_id, kind, target_home, target_id), 'flow_id': flow_id,
           'target_home': target_home, 'target_kind': kind, 'target_id': target_id, 'role': role,
           'amount': flow['amount'], 'basis': '人工核对', 'rule': 'manual', 'confirmed_by': f'{MANUAL_PREFIX}:{device}',
           'at': now(), 'note': why}
    others = [l['flow_id'] for l in links if (l['target_kind'], l['target_home'], l['target_id']) ==
              (kind, target_home, target_id) and l['flow_id'] != flow_id]
    result = {'link': row, 'replaced': [l['link_id'] for l in mine],
              'target_also_linked_from': others, 'applied': False}
    if not apply:
        return result
    kept = [l for l in links if l['flow_id'] != flow_id]
    kept.append(row)
    with _manual_tables(home, 'flow_links') as stage:
        write_csv(table_path(stage, 'flow_links'), fields('flow_links'), kept)
        _append_decision(stage, device, 'flow_link', flow_id, 'target', 'set', f'{target_home}:{kind}:{target_id}', why)
        audit(stage, device, [{'entity_type': 'flow_link', 'entity_id': row['link_id'], 'event': 'manual_link',
                              'note': f'{flow_id}→{target_home}:{target_id}；{why}'}])
    result['applied'] = True
    return result


def link_remove(home, device: str, link_id: str, *, why: str = '人工解除归并', apply: bool = False) -> dict:
    links = read_csv(table_path(home, 'flow_links'), fields('flow_links'))
    hit = [l for l in links if l['link_id'] == link_id]
    if not hit:
        raise FlowError(f'没有这条归并：{link_id}')
    result = {'removed': hit[0], 'applied': False}
    if apply:
        row = hit[0]
        with _manual_tables(home, 'flow_links') as stage:
            write_csv(table_path(stage, 'flow_links'), fields('flow_links'), [l for l in links if l['link_id'] != link_id])
            # 同时记录reject，防止下次refresh自动规则又把同一条错误归并复生
            _append_decision(stage, device, 'flow_link', row['flow_id'], 'target', 'reject',
                             f'{row["target_home"]}:{row["target_kind"]}:{row["target_id"]}', why)
            audit(stage, device, [{'entity_type': 'flow_link', 'entity_id': link_id, 'event': 'manual_unlink',
                                  'note': f'{row["flow_id"]}→{row["target_home"]}:{row["target_id"]}；{why}'}])
        result['applied'] = True
    return result


def mark(home, device: str, flow_ids: list[str], cls: str, why: str, *, apply: bool = False) -> dict:
    """手工财务分类。cls为空表示撤销人工分类，下次refresh按规则重算。"""
    if cls and cls not in MANUAL_CLASSES:
        raise FlowError(f'分类应为{"/".join(MANUAL_CLASSES)}')
    why = _need_why(why) if cls else ''
    flows = read_csv(table_path(home, 'flow_records'), fields('flow_records'))
    by_id = {f['flow_id']: f for f in flows}
    missing = [i for i in flow_ids if i not in by_id]
    if missing:
        raise FlowError(f'没有这些流水：{missing}')
    changes = []
    for fid in flow_ids:
        f = by_id[fid]
        before = f.get('classification', '')
        if cls:
            f['classification'], f['class_basis'], f['rule_version'] = cls, f'{MANUAL_PREFIX}：{why}', MANUAL_PREFIX
        elif (f.get('class_basis') or '').startswith(MANUAL_PREFIX):
            f['class_basis'], f['rule_version'] = '', ''
        changes.append({'flow_id': fid, 'before': before, 'after': f['classification'] if cls else '（按规则重算）'})
    result = {'changes': changes, 'applied': False}
    if apply:
        with _manual_tables(home, 'flow_records') as stage:
            write_csv(table_path(stage, 'flow_records'), fields('flow_records'), flows)
            for c in changes:
                _append_decision(stage, device, 'flow_record', c['flow_id'], 'classification',
                                 'set' if cls else 'clear', cls, why)
            audit(stage, device, [{'entity_type': 'flow_record', 'entity_id': c['flow_id'], 'event': 'manual_class',
                                  'note': f'{c["before"]}→{c["after"]}；{why}'} for c in changes])
        result['applied'] = True
    return result


def categorize(home, device: str, flow_ids: list[str], category: str, subcategory: str, why: str,
               *, tags: str = '', apply: bool = False) -> dict:
    """手工覆写消费类目（与财务classification正交）；category为空表示撤销人工类目。"""
    why = _need_why(why) if category else ''
    flows = read_csv(table_path(home, 'flow_records'), fields('flow_records'))
    by_id = {f['flow_id']: f for f in flows}
    missing = [i for i in flow_ids if i not in by_id]
    if missing:
        raise FlowError(f'没有这些流水：{missing}')
    changes = []
    for fid in flow_ids:
        f = by_id[fid]
        before = f'{f.get("spend_category", "")}/{f.get("spend_subcategory", "")}'
        if category:
            f['spend_category'] = category
            f['spend_subcategory'] = subcategory or category
            if tags:
                f['tags'] = tags
            f['category_basis'] = f'{MANUAL_PREFIX}：{why}'
            f['taxonomy_version'] = MANUAL_PREFIX
        elif (f.get('category_basis') or '').startswith(MANUAL_PREFIX):
            f['category_basis'], f['taxonomy_version'] = '', ''
        after = f'{category}/{subcategory or category}' if category else '（按规则重算）'
        changes.append({'flow_id': fid, 'before': before, 'after': after})
    result = {'changes': changes, 'applied': False}
    if apply:
        with _manual_tables(home, 'flow_records') as stage:
            write_csv(table_path(stage, 'flow_records'), fields('flow_records'), flows)
            for c in changes:
                _append_decision(stage, device, 'flow_record', c['flow_id'], 'spend_category',
                                 'set' if category else 'clear', f'{category}/{subcategory}', why)
            audit(stage, device, [{'entity_type': 'flow_record', 'entity_id': c['flow_id'], 'event': 'manual_category',
                                  'note': f'{c["before"]}→{c["after"]}；{why}'} for c in changes])
        result['applied'] = True
    return result


def _settlement_change(home, device, row, remove, action, why):
    from uuid import uuid4
    from .store import write_json, recover_settlement

    stamp, token = now(), uuid4().hex
    sid = row['settlement_id'] if row else remove[0]
    decision = dict(
        decision_id=stable_id('DEC', token),
        subject_type='settlement',
        subject_id=sid,
        field='received_amount',
        action=action,
        value=row['received_amount'] if row else '',
        why=why,
        actor=device,
        at=stamp,
    )
    event = dict(
        event_id=stable_id('EV', token),
        event_time=stamp,
        entity_type='settlement',
        entity_id=sid,
        event='manual_settle' if row else 'manual_unsettle',
        actor=device,
        note=why,
    )
    write_json(
        home / '.local' / 'pending_settlement.json', dict(row=row, remove=remove, decision=decision, event=event)
    )
    recover_settlement(home)


def settle_add(
    home,
    device,
    view,
    serial_no,
    payee,
    received_amount,
    why,
    *,
    expected_amount='',
    flow_id='',
    deduction_amount='',
    currency='CNY',
    received_at='',
    status='人工确认到账',
    apply=False,
):
    from datetime import date
    from .store import fmt_money, money

    why = _need_why(why)
    received, expected = money(received_amount), money(expected_amount)
    if received is None or received < 0 or (expected_amount != '' and (expected is None or expected < 0)):
        raise FlowError('到账金额和应收金额须为非负金额')
    if any(value is not None and value != value.quantize(money('0.01')) for value in (received, expected)):
        raise FlowError('金额精度最多到分')
    if not payee.strip() or not serial_no.strip():
        raise FlowError('学校单号和收款人不能为空')
    if received_at:
        try:
            date.fromisoformat(received_at)
        except ValueError as exc:
            raise FlowError('到账日期格式应为YYYY-MM-DD') from exc
    target = table_path(home, 'settlements')
    rows = read_csv(target, fields('settlements'))
    same = [r for r in rows if (r['serial_no'], r['payee']) == (serial_no, payee)]
    school = next((r for r in view.get('school_rows', []) if r['serial_no'] == serial_no), None)
    if not same and school is None and not any(c.get('serial') == serial_no for c in view.get('cases', [])):
        raise FlowError('没有对应学校单据或案件')
    if school and school.get('payees') and payee not in school['payees'].split('；'):
        raise FlowError('收款人与学校单据不符')
    if currency != 'CNY':
        raise FlowError('学校结算币种须为CNY')
    if serial_no in {sn for c in view.get('cases', []) for sn in c.get('cancelled_serials', [])}:
        raise FlowError('已撤销的单据不可新增到账')
    manual = [r for r in same if r['basis'].startswith('人工')]
    bounds = {money(r.get('expected_amount')) for r in manual} - {None}
    if expected is None:
        expected = next(iter(bounds), None)
    if expected is None:
        expected = next((money(r['expected_amount']) for r in same if r.get('expected_amount')), None)
    if school:
        from .chain import _shares
        documented = _shares(school, [c for c in view.get('cases', []) if c.get('serial') == serial_no]).get(payee)
        if expected is None:
            expected = documented
        total = money(school.get('total_amount'))
        if total is not None and expected is not None and expected > total:
            raise FlowError('原应收金额超过整单申报额')
    if bounds and bounds != {expected}:
        raise FlowError('同一收款人的原应收金额不一致')
    prior = sum((money(r.get(k)) or 0) for r in manual for k in ('received_amount', 'deduction_amount'))
    cut = money(deduction_amount)
    if deduction_amount != '' and (cut is None or cut < 0 or cut != cut.quantize(money('0.01'))):
        raise FlowError('核减金额须为非负且精确到分')
    if status == '审核核减' and cut is None and expected is not None:
        cut = expected - prior - received
    if (status == '审核核减' and (cut is None or cut <= 0)) or (cut and expected is None):
        raise FlowError('审核核减需要明确的原应收和核减额')
    if expected is not None and prior + received + (cut or 0) > expected:
        raise FlowError('累计到账与核减超过应收金额')
    if flow_id:
        f = next((f for f in read_csv(table_path(home, 'flow_records')) if f['flow_id'] == flow_id), None)
        if (not f or f.get('direction') != '收入' or f.get('dup_of') or f.get('holder') not in ('', None, payee)
                or (f.get('currency') or 'CNY') != currency):
            raise FlowError('流水不存在或方向、持有人、币种不符')
        reserved = 0
        for r in rows:
            fids = (r.get('flow_id') or '').split(';')
            if flow_id not in fids or not r.get('serial_no') or (r in same and r not in manual):
                continue
            # Automatic rows joined several full bank credits, manual rows name one.
            reserved += money(f['amount'] if len(fids) > 1 else r['received_amount']) or 0
        if reserved + received > (money(f.get('amount')) or 0):
            raise FlowError('分配金额超过流水剩余额度')
    # Carry forward only school metadata, never another receipt's bank evidence.
    row = {k: same[0].get(k,'') for k in ('claim_ref','school_observed_at','school_status','voucher_date')} if same else {}
    row.update(
        settlement_id=stable_id('STM', serial_no, payee, flow_id, received_at, received, why, status, cut),
        flow_id=flow_id, deduction_amount=fmt_money(cut), evidence_level='manual_confirmed', allocation_ids='',
        serial_no=serial_no,
        payee=payee,
        received_amount=fmt_money(received),
        expected_amount=fmt_money(expected) if expected is not None else row.get('expected_amount', ''),
        received_at=received_at,
        basis='人工：' + why,
        source='人工登记',
        note=status,
        school_status=(school or {}).get('status_name', row.get('school_status', '')),
    )
    if any(r['settlement_id'] == row['settlement_id'] for r in manual):
        raise FlowError('同一条人工到账已登记')
    if apply:
        _settlement_change(home, device, row, [r['settlement_id'] for r in same if r not in manual], 'set', why)
    return {'settlement': row, 'applied': apply}


def settle_remove(home, device, settlement_id, *, why='人工撤销到账记录', apply=False):
    why = _need_why(why)
    target = table_path(home, 'settlements')
    rows = read_csv(target, fields('settlements'))
    hit = next((r for r in rows if r['settlement_id'] == settlement_id and r['basis'].startswith('人工')), None)
    if not hit:
        raise FlowError('没有对应人工到账记录')
    if apply:
        _settlement_change(home, device, None, [settlement_id], 'clear', why)
    return {'removed':hit,'applied':apply}


settle_del = settle_remove
