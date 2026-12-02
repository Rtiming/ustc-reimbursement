"""收件预览、表头推演与按已结束账期编制的取数计划，三个入口均只读。"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import shlex
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path
from xml.etree.ElementTree import ParseError

from . import coverage, parsers
from .unlock import _is_aes, member_name
from .parsers import orders, table
from .parsers.table import read_rows
from .schema import fields, path as table_path
from .store import FlowError, audit, now, read_csv, sha256_file, stable_id, write_csv, write_lock

_HEADERS = {
    'occurred_at': '交易日期 日期 时间 交易时间 记账日期 记账日 下单时间 date datetime timestamp transaction_date ordered_at',
    'amount': '金额 交易金额 人民币金额 amount transaction_amount',
    'debit': '借方 借方金额 支出金额 支出 取款金额 debit withdrawal withdrawals',
    'credit': '贷方 贷方金额 收入金额 收入 存入金额 credit deposit deposits',
    'counterparty': '对方户名 对方名称 对方账户名 对方户名名称 对手户名 对手名称 交易对方 交易对手 收款人 商户名称 店铺名称 卖家昵称 merchant payee counterparty',
    'description': '摘要 交易摘要 说明 商品名称 商品标题 description memo narrative',
    'direction': '收支 收/支 收支方向 交易方向 direction',
    'txn_ref': '交易单号 交易号 流水号 交易流水号 支付宝交易号 transaction_id transaction_ref reference',
    'platform_order_ref': '订单编号 订单号 平台订单号 order_no order_id',
    'payable_amount': '实付款 实付金额 应付金额 paid_amount total_paid',
}


def _key(value):
    return re.sub(r'[\s_（）()/-]|人民币|元$', '', value.casefold())


def sniff_unknown_table(path: Path) -> dict:
    suffix = path.suffix.lower()
    native_orders = False
    if suffix == '.json':
        obj = json.loads(path.read_text(encoding='utf-8-sig'))
        native_orders = isinstance(obj, list) or (isinstance(obj, dict) and 'orders' in obj)
        if isinstance(obj, dict):
            obj = next((obj[k] for k in ('orders', 'rows', 'records', 'data') if isinstance(obj.get(k), list)), [])
        if not isinstance(obj, list):
            raise FlowError('JSON表格需要行数组')
        if obj and isinstance(obj[0], dict):
            rows = [list(dict.fromkeys(k for row in obj[:200] if isinstance(row, dict) for k in row))]
        else:
            rows = [[str(c) for c in row] for row in obj[:200] if isinstance(row, list)]
    elif suffix in {'.csv', '.xlsx', '.xlsm'}:
        rows = read_rows(path, {})
    else:
        raise FlowError('仅支持CSV、XLSX与JSON表格')
    lookup = {_key(label): field for field, labels in _HEADERS.items() for label in [field, *labels.split()]}
    best, header, index = {}, [], None
    for pos, row in enumerate(rows[:200]):
        mapped = {}
        for col in row:
            field = lookup.get(_key(col))
            if field:
                mapped.setdefault(field, [col])
        if len(mapped) > len(best):
            best, header, index = mapped, row, pos

    cols = best.copy()
    order = all(k in cols for k in ('platform_order_ref', 'payable_amount', 'occurred_at'))
    required = ['ordered_at', 'platform_order_ref', 'payable_amount'] if order else ['occurred_at']
    if order:
        for old, new in [
            ('occurred_at', 'ordered_at'),
            ('counterparty', 'merchant'),
            ('description', 'item_title'),
            ('txn_ref', 'payment_ref'),
        ]:
            if old in cols:
                cols[new] = cols.pop(old)
        cols = {k: v for k, v in cols.items() if k in {*required, 'merchant', 'item_title', 'payment_ref'}}
    else:
        if 'payable_amount' in cols:
            cols.setdefault('amount', cols.pop('payable_amount'))
        required += [next((k for k in ('amount', 'debit', 'credit') if k in cols), 'amount')]

    signature = ','.join(header)
    if index is not None and suffix == '.csv':
        # detect读取原文；保留导出器实际写出的引号和字段空格。
        raw = path.read_bytes()
        for encoding in ('utf-8-sig', 'gb18030'):
            try:
                lines = raw.decode(encoding).splitlines(keepends=True)
                break
            except UnicodeDecodeError:
                continue
        reader = csv.reader(lines)
        start = 0
        for pos, _ in enumerate(reader):
            if pos == index:
                signature = ''.join(lines[start : reader.line_num]).rstrip('\r\n')
                break
            start = reader.line_num
    name = 'draft_' + hashlib.sha256(signature.encode()).hexdigest()[:12]
    profile = dict(
        schema=parsers.PROFILE_SCHEMA,
        name=name,
        version='1',
        verification_status='draft',
        channel='待确认',
        format='order_table' if order else 'table',
        formats=['csv' if suffix == '.json' else suffix[1:]],
        columns=cols,
        header={'required': required},
        detect={'any_line_contains': [signature] if signature else []},
        direction_map={
            '收入': '收入',
            '支出': '支出',
            '借': '支出',
            '贷': '收入',
            'debit': '支出',
            'credit': '收入',
        },
    )
    if order:
        profile['platform'] = '待确认'
    native_orders = (
        native_orders
        and order
        and 'ordered_at' in header
        and 'payable_amount' in header
        and ('order_id' in header or 'platform_order_ref' in header)
    )
    if native_orders:
        profile.update(format='order_json', formats=['json'], detect={'any_line_contains': ['"payable_amount"']})
    complete = all(k in cols for k in required)
    return dict(
        header_row=None if index is None else index + 1,
        mapping=best,
        profile=profile,
        confidence=round((0.65 if complete else 0) + 0.35 * len(best) / max(1, len(header)), 2),
        usable=complete,
        preparation='将JSON行按所列字段导出CSV，再使用此配置' if suffix == '.json' and not native_orders else '',
        header=header,
    )


def _detect(path, registry):
    try:
        return parsers.detect(path, registry)
    except FlowError:
        if path.suffix.lower() not in {'.csv', '.xlsx', '.xlsm'}:
            raise
        text = parsers.head_text(path)
        hits = [p for p in registry.values() if p.detect(path, text)]
        if len(hits) < 2:
            raise
        # 旧淘宝配置也接收“闲鱼订单明细”。只用实际表头消除歧义。
        matches = []
        for parser in hits:
            if not parser.profile.get('columns'):
                raise
            finder = orders._find_header if parser.entity_kind == 'order' else table._find_header
            try:
                finder(read_rows(path, parser.profile), parser.profile)
            except FlowError:
                continue
            matches.append(parser)
        names = {p.name for p in matches}
        if names == {'order_taobao', 'order_xianyu'}:
            return registry['order_xianyu']
        if len(matches) == 1:
            return matches[0]
        raise


def _inspect(path, item, registry):
    suffix = path.suffix.lower()
    command = ['python3', 'tools/flow_ledger']
    if suffix == '.eml':
        with path.open('rb') as handle:
            msg = BytesParser(policy=policy.default).parse(handle)
        item['attachments'] = [
            {'filename': p.get_filename(), 'size': len(p.get_payload(decode=True) or b'')}
            for p in msg.walk()
            if p.get_filename() or p.get_content_disposition() == 'attachment'
        ]
        item['command'] = shlex.join(
            command + ['eml-extract', str(path), '--out', str(path.with_suffix('.attachments'))]
        )
        return 'eml_files'
    if suffix == '.zip':
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            item['members'] = [member_name(m) for m in members]
            item['encryption'] = sorted(
                {'AES' if _is_aes(m) else 'ZipCrypto' for m in members if m.flag_bits & 1 or _is_aes(m)}
            )
        if item['encryption']:
            item['command'] = shlex.join(
                command + ['unlock', str(path), '--out', str(path.with_suffix('.unlocked'))]
            )
            return 'encrypted_zip'
        return 'unknown_files'
    try:
        parser = _detect(path, registry)
    except FlowError as exc:
        item['reason'] = str(exc)
        if suffix in {'.csv', '.xlsx', '.xlsm', '.json'}:
            item['sniff'] = sniff_unknown_table(path)
        return 'unknown_files'
    action = 'order-import' if parser.entity_kind == 'order' else 'import'
    item.update(
        parser_name=parser.name,
        entity_kind=parser.entity_kind,
        maturity=getattr(parser, 'maturity', parser.profile.get('verification_status', '未声明')),
        command=shlex.join(command + [action, str(path), '--parser', parser.name]),
    )
    return 'ready_to_import'


def scan_dropzone(home: Path, drop_dir: Path) -> dict:
    if not drop_dir.is_dir():
        raise FlowError(f'待导入目录不存在：{drop_dir}')
    result = {k: [] for k in ('already_imported', 'encrypted_zip', 'eml_files', 'ready_to_import', 'unknown_files')}
    imported = {r['sha256']: r.get('source_id') for r in read_csv(home / 'flow_sources.csv') if r.get('sha256')}
    registry = parsers.load([home / 'parsers'])
    seen = {}
    for root, dirs, files in os.walk(drop_dir):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
        for name in sorted(files):
            path = Path(root) / name
            if (
                name.startswith(('.', 'media-receipt-'))
                or name == '清单.json'
                or path.is_symlink()
                or not path.is_file()
            ):
                continue
            item = {'path': str(path)}
            try:
                digest = item['sha256'] = sha256_file(path)
                if digest in imported:
                    group = 'already_imported'
                    item['source_id'] = imported[digest]
                else:
                    group = _inspect(path, item, registry)
                if digest in seen:
                    item['duplicate_of'] = seen[digest]
                    item.pop('command', None)
                seen.setdefault(digest, str(path))
            except (
                FlowError,
                OSError,
                ValueError,
                csv.Error,
                zipfile.BadZipFile,
                ParseError,
                IndexError,
                KeyError,
            ) as exc:
                group = 'unknown_files'
                item['reason'] = str(exc)
            result[group].append(item)
    return result


def _method(account):
    text = ' '.join(account.get(k, '') for k in ('account_id', 'kind', 'institution', 'statement_sources')).upper()
    if '信用卡' in text or 'EML' in text:
        return '邮箱EML'
    if any(w in text for w in ('微信', 'WECHAT')):
        return '微信手机导出'
    if any(w in text for w in ('支付宝', 'ALIPAY', 'YUEBAO', 'HUABEI')):
        return '支付宝邮件'
    if any(w in text for w in ('订单', '拼多多', '闲鱼', '淘宝', '京东', 'JD-')):
        return '平台订单'
    if any(w in text for w in ('借记卡', '银行', '银行卡', '数字人民币')):
        return '银行App流水'
    return '核实账户取数方式'


def build_fetch_plan(home: Path, config: dict, flows: list[dict], sources: list[dict], *, as_of: str = '') -> dict:
    accounts = read_csv(home / 'accounts.csv')
    report = coverage.compute_coverage(accounts, sources, flows, as_of=as_of)
    registry = {a['account_id']: a for a in accounts}
    tasks = []
    for aid, row in report['accounts'].items():
        acc = registry.get(aid, row)
        missing = row['missing_months']
        observed = row['observed_months']
        tasks.append(dict(**row, latest_covered_month=row['last_covered'] or '',
                          latest_observed_month=observed[-1] if observed else '',
                          coverage_basis='账单声明完整月或零交易月证明',
                          history_start_basis='账户启用日' if acc.get('active_from') else
                          ('最早可见记录' if observed or row['first_covered'] else '历史起点未知'),
                          method=_method(acc), priority='高' if len(missing) > 1 else '中' if missing else '低'))
    return dict(as_of=report['as_of'], through_month=report['target_complete_month'],
                tasks=sorted(tasks, key=lambda a: (-len(a['missing_months']), a['account_id'])))


def update_fetch_cycle(home: Path, month: str, account_id: str, channel: str, stage: str, *,
                       owner_interventions=None, intervention_reasons=None, source_ids=None,
                       note=None, apply=False, device='') -> dict:
    """每账户/月/渠道一个周期；介入次数取累计值，重放同一状态不改时间。"""
    from contextlib import nullcontext

    if not re.fullmatch(r'\d{4}-(0[1-9]|1[0-2])', month) or not account_id or not channel or not stage:
        raise FlowError('请指定合法月份、账户、渠道与阶段')
    if owner_interventions is not None and (type(owner_interventions) is not int or owner_interventions < 0):
        raise FlowError('介入次数须为非负整数')
    if apply and not device:
        raise FlowError('写入取数周期需要设备身份')
    with write_lock(home, device) if apply else nullcontext():
        path = table_path(home, 'fetch_cycles')
        rows = read_csv(path, fields('fetch_cycles'))
        key = stable_id('CYCLE', month, account_id, channel)
        old = next((r for r in rows if r['cycle_id'] == key), {})
        row = {k: old.get(k, '') for k in fields('fetch_cycles')}
        row.update(cycle_id=key, month=month, account_id=account_id, channel=channel, stage=stage)
        if note is not None:
            row['note'] = note
        for k, values in [('source_ids', source_ids), ('intervention_reasons', intervention_reasons)]:
            if values is not None:
                values = values.split(';') if isinstance(values, str) else values
                row[k] = ';'.join(dict.fromkeys(filter(None, [*row[k].split(';'), *values])))
        if owner_interventions is not None:
            row['owner_interventions'] = str(owner_interventions)
        changed = row != old
        if apply and changed:
            row['updated_at'] = now()
            write_csv(path, fields('fetch_cycles'), [r for r in rows if r['cycle_id'] != key] + [row])
            audit(home, device, [dict(entity_type='fetch_cycle', entity_id=key, event=stage,
                                      evidence=row['source_ids'], note=json.dumps(
                                          {k: row[k] for k in ('owner_interventions', 'intervention_reasons', 'note')},
                                          ensure_ascii=False))])
        return dict(row=row, changed=changed, applied=apply and changed)
