"""平台订单与行项解析器（美团/饿了么/京东/淘宝/滴滴/12306等外卖、电商、出行平台）。

支持两种配置格式：
  - format: "order_table"（CSV/XLSX导出的订单明细表，同一订单号多行自动聚合为1个order＋多条order_items）
  - format: "order_json"（JSON对象数组或{"orders":[...]}结构，每单可自带items数组）

核心守恒：
  - 每条行项严格满足 net_amount = gross_amount - discount_amount + fee_amount；
  - 若平台未给行级折扣/运费分摊，采用最大余数法精确到分（0.01元）分摊到各行，保证 sum(item.net) == order.payable_amount；
  - 所有卡号/长数字串按mask_digits遮蔽，订单号/SKU保持原文本。
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from ..store import FlowError, fmt_money, iso, mask_digits, money, norm_ref, parse_time, stable_id
from . import Parser
from .table import excel_time, read_rows

ORDER_LOGICAL = (
    'platform_order_ref', 'parent_order_ref', 'ordered_at', 'merchant', 'status', 'currency',
    'items_amount', 'fee_amount', 'discount_amount', 'payable_amount', 'payment_channel', 'payment_ref',
    'line_no', 'sku_ref', 'item_title', 'quantity', 'gross_amount', 'item_discount', 'item_fee',
    'net_amount', 'reimb_scope', 'spend_category', 'spend_subcategory', 'note',
)


def _to_cents(value: Decimal) -> int:
    return int((value * 100).quantize(Decimal('1')))


def _from_cents(cents: int) -> Decimal:
    return (Decimal(cents) / Decimal(100)).quantize(Decimal('0.01'))


def distribute_cents(total_cents: int, weights: list[tuple[str, int]]) -> dict[str, int]:
    """最大余数法分摊整数分：按weights权重分配total_cents，余数按余数降序、同余数按稳定item_id打破平局。"""
    if not weights:
        return {}
    sign = -1 if total_cents < 0 else 1
    target = abs(total_cents)
    weight_sum = sum(max(w, 0) for _, w in weights)
    if weight_sum == 0:
        # 权重全为0时均分
        base, rem = divmod(target, len(weights))
        ordered = sorted(weights, key=lambda x: x[0])
        return {iid: sign * (base + (1 if idx < rem else 0)) for idx, (iid, _) in enumerate(ordered)}
    floors: dict[str, int] = {}
    remainders: list[tuple[Decimal, str]] = []
    allocated = 0
    for iid, w in weights:
        exact = Decimal(target) * Decimal(max(w, 0)) / Decimal(weight_sum)
        fl = int(exact)
        floors[iid] = fl
        allocated += fl
        remainders.append((exact - Decimal(fl), iid))
    left = target - allocated
    # 余数从大到小，平局用稳定item_id升序确保确定性
    remainders.sort(key=lambda pair: (-pair[0], pair[1]))
    for _, iid in remainders[:left]:
        floors[iid] += 1
    return {iid: sign * val for iid, val in floors.items()}


def allocate_order_items(order: dict, items: list[dict]) -> list[dict]:
    """补齐并验证订单行项金额守恒：sum(item.net_amount) == order.payable_amount。"""
    payable = money(order.get('payable_amount'))
    if payable is None or not items:
        return items
    fee_total = money(order.get('fee_amount')) or Decimal('0.00')
    disc_total = money(order.get('discount_amount')) or Decimal('0.00')
    # 检查是否全部行项已给出显式净额且闭合
    explicit_nets = [money(it.get('net_amount')) for it in items]
    if all(n is not None for n in explicit_nets) and sum(explicit_nets, Decimal('0.00')) == payable:
        for it, net in zip(items, explicit_nets):
            gross = money(it.get('gross_amount'))
            disc = money(it.get('discount_amount')) or Decimal('0.00')
            fee = money(it.get('fee_amount')) or Decimal('0.00')
            if gross is None:
                gross = net + disc - fee
            it['gross_amount'] = fmt_money(gross)
            it['discount_amount'] = fmt_money(disc)
            it['fee_amount'] = fmt_money(fee)
            it['net_amount'] = fmt_money(net)
        return items

    # 否则按各行gross_amount权重分摊订单级fee与discount（若差额仍不闭合，归入折扣调整项）
    gross_cents: list[tuple[str, int]] = []
    for it in items:
        g = money(it.get('gross_amount'))
        if g is None:
            g = money(it.get('net_amount')) or Decimal('0.00')
        gross_cents.append((it['item_id'], _to_cents(g)))
    sum_gross = sum(c for _, c in gross_cents)
    payable_c = _to_cents(payable)
    fee_c = _to_cents(fee_total)
    # 若未显式提供discount_amount，由 gross + fee - payable 推出净优惠
    if disc_total == Decimal('0.00') and sum_gross > 0 and sum_gross + fee_c != payable_c:
        disc_c = sum_gross + fee_c - payable_c
        order['discount_amount'] = fmt_money(_from_cents(disc_c))
    else:
        disc_c = _to_cents(disc_total)
        # 若仍存在平台凑整差额，并入折扣以保证逐分守恒
        if sum_gross > 0 and sum_gross + fee_c - disc_c != payable_c:
            disc_c = sum_gross + fee_c - payable_c
            order['discount_amount'] = fmt_money(_from_cents(disc_c))

    if sum_gross == 0:
        # 仅知总实付、各行原价缺失时，直接将实付按行均分
        net_map = distribute_cents(payable_c, [(it['item_id'], 1) for it in items])
        for it in items:
            n = _from_cents(net_map[it['item_id']])
            it['gross_amount'] = fmt_money(n)
            it['discount_amount'] = '0.00'
            it['fee_amount'] = '0.00'
            it['net_amount'] = fmt_money(n)
        return items

    fee_map = distribute_cents(fee_c, gross_cents)
    disc_map = distribute_cents(disc_c, gross_cents)
    for it, (_, gc) in zip(items, gross_cents):
        fc = fee_map[it['item_id']]
        dc = disc_map[it['item_id']]
        nc = gc - dc + fc
        it['gross_amount'] = fmt_money(_from_cents(gc))
        it['discount_amount'] = fmt_money(_from_cents(dc))
        it['fee_amount'] = fmt_money(_from_cents(fc))
        it['net_amount'] = fmt_money(_from_cents(nc))
    return items


def parser_from_profile(profile: dict, origin: str) -> Parser:
    for key in ('name', 'version', 'platform'):
        if not profile.get(key):
            raise FlowError(f'{origin}: 缺少{key}')
    fmt = profile.get('format', 'order_table')
    if fmt == 'order_table':
        cols = profile.get('columns') or {}
        unknown = set(cols) - set(ORDER_LOGICAL)
        if unknown:
            raise FlowError(f'{origin}: 未知订单列名{sorted(unknown)}')
    markers = (profile.get('detect') or {}).get('any_line_contains') or []
    default_exts = ['json'] if fmt == 'order_json' else ['csv', 'xlsx', 'json']
    suffixes = {'.' + s.lower().lstrip('.') for s in profile.get('formats', default_exts)}

    def detect(path: Path, text: str) -> bool:
        return path.suffix.lower() in suffixes and bool(markers) and any(m in text for m in markers)

    return Parser(
        name=profile['name'], version=str(profile['version']),
        channel=profile.get('channel') or profile['platform'],
        kind=profile.get('kind', '平台订单'), detect=detect,
        parse=lambda p: parse_orders(p, profile), origin=origin,
        entity_kind='order', profile=profile,
    )


def _find_header(rows: list[list[str]], profile: dict) -> tuple[int, dict[str, int]]:
    columns = profile.get('columns') or {}
    required = (profile.get('header') or {}).get('required') or ['platform_order_ref', 'ordered_at']
    for index, row in enumerate(rows[:100]):
        cells = [re.sub(r'\s+', '', c) for c in row]
        mapping = {}
        for logical, names in columns.items():
            for name in names:
                key = re.sub(r'\s+', '', name)
                if key in cells:
                    mapping[logical] = cells.index(key)
                    break
        if all(r in mapping for r in required):
            return index, mapping
    raise FlowError(f'订单表没找到表头（需要{required}）；检查配置{profile["name"]}')


def parse_orders(path: Path, profile: dict) -> dict:
    if path.suffix.lower() == '.json':
        return _parse_order_json(path, profile)
    return _parse_order_table(path, profile)


def _parse_order_json(path: Path, profile: dict) -> dict:
    raw = json.loads(path.read_text(encoding='utf-8'))
    entries = raw.get('orders', []) if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        raise FlowError(f'{path.name}：JSON订单应为列表或含orders字段的对象')
    platform = profile['platform']
    skip_status = profile.get('skip_status') or []
    orders, items, skipped = [], [], {}
    for idx, entry in enumerate(entries, 1):
        status = str(entry.get('status') or '')
        hit = next((s for s in skip_status if s and s in status), None)
        if hit:
            skipped[hit] = skipped.get(hit, 0) + 1
            continue
        ref = norm_ref(str(entry.get('platform_order_ref') or entry.get('order_id') or ''))
        when = parse_time(str(entry.get('ordered_at') or ''))
        if not ref or not when:
            skipped['缺少单号或时间'] = skipped.get('缺少单号或时间', 0) + 1
            continue
        payable = money(entry.get('payable_amount'))
        if payable is None:
            skipped['金额无法识别'] = skipped.get('金额无法识别', 0) + 1
            continue
        oid = stable_id('ORD', platform, ref)
        order = {
            'order_id': oid, 'locator': f'第{idx}单', 'platform': platform,
            'platform_order_ref': ref, 'parent_order_ref': norm_ref(str(entry.get('parent_order_ref') or '')),
            'merchant_norm': mask_digits(str(entry.get('merchant') or entry.get('merchant_norm') or '')),
            'ordered_at': iso(when), 'time_basis': profile.get('time_basis', '下单时间'),
            'status': status, 'currency': str(entry.get('currency') or profile.get('currency', 'CNY')),
            'items_amount': fmt_money(money(entry.get('items_amount'))),
            'fee_amount': fmt_money(money(entry.get('fee_amount')) or Decimal('0.00')),
            'discount_amount': fmt_money(money(entry.get('discount_amount')) or Decimal('0.00')),
            'payable_amount': fmt_money(payable),
            'payment_channel': str(entry.get('payment_channel') or ''),
            'payment_ref': norm_ref(str(entry.get('payment_ref') or '')),
            'spend_category': str(entry.get('spend_category') or profile.get('default_category', '')),
            'spend_subcategory': str(entry.get('spend_subcategory') or profile.get('default_subcategory', '')),
            'note': mask_digits(str(entry.get('note') or '')),
        }
        raw_items = entry.get('items') or []
        order_items = []
        for lno, it in enumerate(raw_items, 1):
            sku = norm_ref(str(it.get('sku_ref') or ''))
            title = mask_digits(str(it.get('title') or ''))
            line_no = str(it.get('line_no') or lno)
            iid = stable_id('OI', oid, sku or line_no, title, lno)
            order_items.append({
                'item_id': iid, 'order_id': oid, 'line_no': line_no, 'sku_ref': sku, 'title': title,
                'quantity': str(it.get('quantity') or '1'),
                'gross_amount': fmt_money(money(it.get('gross_amount'))),
                'discount_amount': fmt_money(money(it.get('discount_amount'))),
                'fee_amount': fmt_money(money(it.get('fee_amount'))),
                'net_amount': fmt_money(money(it.get('net_amount'))),
                'currency': str(it.get('currency') or order['currency']),
                'status': str(it.get('status') or status),
                'reimb_scope': str(it.get('reimb_scope') or ''),
                'spend_category': str(it.get('spend_category') or order['spend_category']),
                'spend_subcategory': str(it.get('spend_subcategory') or order['spend_subcategory']),
                'expense_ref': str(it.get('expense_ref') or ''),
                'note': mask_digits(str(it.get('note') or '')),
            })
        if not order_items:
            iid = stable_id('OI', oid, '1', order['merchant_norm'])
            order_items.append({
                'item_id': iid, 'order_id': oid, 'line_no': '1', 'sku_ref': '',
                'title': order['merchant_norm'] or platform, 'quantity': '1',
                'gross_amount': order['items_amount'] or order['payable_amount'],
                'discount_amount': order['discount_amount'], 'fee_amount': order['fee_amount'],
                'net_amount': order['payable_amount'], 'currency': order['currency'],
                'status': status, 'reimb_scope': '', 'spend_category': order['spend_category'],
                'spend_subcategory': order['spend_subcategory'], 'expense_ref': '', 'note': '',
            })
        allocate_order_items(order, order_items)
        if not order['items_amount']:
            order['items_amount'] = fmt_money(sum((money(i['gross_amount']) or Decimal('0')) for i in order_items))
        orders.append(order)
        items.extend(order_items)
    dates = sorted(o['ordered_at'][:10] for o in orders)
    return {'orders': orders, 'items': items, 'records': orders, 'skipped': skipped,
            'period_start': dates[0] if dates else '', 'period_end': dates[-1] if dates else ''}


def _parse_order_table(path: Path, profile: dict) -> dict:
    rows = read_rows(path, profile)
    header_index, mapping = _find_header(rows, profile)
    platform = profile['platform']
    skip_status = profile.get('skip_status') or []
    grouped: dict[str, dict] = {}
    grouped_items: dict[str, list[dict]] = defaultdict(list)
    skipped: dict[str, int] = {}
    for offset, row in enumerate(rows[header_index + 1:], start=header_index + 2):
        cell = lambda name: row[mapping[name]].strip() if name in mapping and mapping[name] < len(row) else ''  # noqa: E731
        ref = norm_ref(cell('platform_order_ref'))
        when = parse_time(cell('ordered_at')) or excel_time(cell('ordered_at'))
        if not ref or not when:
            continue
        status = cell('status')
        hit = next((s for s in skip_status if s and s in status), None)
        if hit:
            skipped[hit] = skipped.get(hit, 0) + 1
            continue
        oid = stable_id('ORD', platform, ref)
        if oid not in grouped:
            payable = money(cell('payable_amount'))
            grouped[oid] = {
                'order_id': oid, 'locator': f'第{offset}行', 'platform': platform,
                'platform_order_ref': ref, 'parent_order_ref': norm_ref(cell('parent_order_ref')),
                'merchant_norm': mask_digits(cell('merchant')),
                'ordered_at': iso(when), 'time_basis': profile.get('time_basis', '下单时间'),
                'status': status, 'currency': cell('currency') or profile.get('currency', 'CNY'),
                'items_amount': fmt_money(money(cell('items_amount'))),
                'fee_amount': fmt_money(money(cell('fee_amount')) or Decimal('0.00')),
                'discount_amount': fmt_money(money(cell('discount_amount')) or Decimal('0.00')),
                'payable_amount': fmt_money(payable),
                'payment_channel': cell('payment_channel'),
                'payment_ref': norm_ref(cell('payment_ref')),
                'spend_category': cell('spend_category') or profile.get('default_category', ''),
                'spend_subcategory': cell('spend_subcategory') or profile.get('default_subcategory', ''),
                'note': mask_digits(cell('note')),
            }
        title = mask_digits(cell('item_title') or cell('merchant'))
        sku = norm_ref(cell('sku_ref'))
        lno = cell('line_no') or str(len(grouped_items[oid]) + 1)
        iid = stable_id('OI', oid, sku or lno, title, offset)
        gross = money(cell('gross_amount'))
        net = money(cell('net_amount'))
        grouped_items[oid].append({
            'item_id': iid, 'order_id': oid, 'line_no': lno, 'sku_ref': sku, 'title': title,
            'quantity': cell('quantity') or '1',
            'gross_amount': fmt_money(gross),
            'discount_amount': fmt_money(money(cell('item_discount'))),
            'fee_amount': fmt_money(money(cell('item_fee'))),
            'net_amount': fmt_money(net),
            'currency': cell('currency') or grouped[oid]['currency'],
            'status': status, 'reimb_scope': cell('reimb_scope'),
            'spend_category': cell('spend_category') or grouped[oid]['spend_category'],
            'spend_subcategory': cell('spend_subcategory') or grouped[oid]['spend_subcategory'],
            'expense_ref': '', 'note': mask_digits(cell('note')),
        })

    orders, items = [], []
    for oid, order in grouped.items():
        its = grouped_items[oid]
        if not order['payable_amount']:
            sum_net = sum((money(i['net_amount']) or money(i['gross_amount']) or Decimal('0')) for i in its)
            order['payable_amount'] = fmt_money(sum_net)
        allocate_order_items(order, its)
        if not order['items_amount']:
            order['items_amount'] = fmt_money(sum((money(i['gross_amount']) or Decimal('0')) for i in its))
        orders.append(order)
        items.extend(its)
    dates = sorted(o['ordered_at'][:10] for o in orders)
    return {'orders': orders, 'items': items, 'records': orders, 'skipped': skipped,
            'period_start': dates[0] if dates else '', 'period_end': dates[-1] if dates else ''}
