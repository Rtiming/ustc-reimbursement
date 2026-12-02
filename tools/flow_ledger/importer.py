"""登记原件并导入流水或平台订单：同一文件、同一笔交易/订单重复导入不会多出记录。"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
from types import SimpleNamespace
from collections import Counter, defaultdict
from functools import wraps
from itertools import chain
from pathlib import Path

from . import parsers as P, store
from .accounts import auto_accounts, new_account, resolve
from .coverage import wallet_accounts
from .schema import fields, path as table_path
from .store import FlowError, audit, mask_digits, money, norm_ref, now, owner_names, read_csv, receipt, sha256_file, stable_id, write_csv


def _strong(channel, record, account):
    for field in ('txn_ref', 'bank_ref'):
        ref = norm_ref(record.get(field, ''))
        if ref not in ('', '/', '-'):
            scope = account if field == 'bank_ref' or channel == '银行直付' else ''
            return (channel, record.get('holder', ''), scope, field, ref)
    return None


def flow_key(channel: str, record: dict, account: str, seen: Counter) -> str:
    strong = _strong(channel, record, account)
    if strong:
        return stable_id('FL', *strong)
    amount = money(record['amount'])
    base = (channel, record.get('holder', ''), account, record['occurred_at'], record['direction'],
            format(amount.normalize(), 'f') if amount is not None else record['amount'],
            record.get('currency') or 'CNY', record['counterparty'])
    seen[base] += 1
    return stable_id('FL', *base, seen[base])


def _archive(home, path, relative, digest):
    root = home.resolve() / '原件'
    dest = home / relative
    if root.is_symlink() or not dest.resolve().is_relative_to(root) or dest.is_symlink():
        raise FlowError('原件目标越出归档目录')
    # 归档路径各级仅由拥有者写；避免副本虽只读却可被共享可写父目录替换。
    directory = home.resolve()
    for part in dest.parent.absolute().relative_to(home.absolute()).parts:
        if part == '..':
            raise FlowError('归档目标含无效路径')
        directory = directory / part
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if directory.is_symlink() or (os.name == 'posix' and directory.stat().st_mode & 0o022):
            raise FlowError('归档目录须由拥有者控制写权限')
    if not dest.exists():
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
            stage = Path(tmp.name)
        try:
            shutil.copyfile(path, stage)
            if sha256_file(stage) != digest:
                raise FlowError('复制期间原件发生变化')
            os.chmod(stage, 0o444)
            os.link(stage, dest)
        finally:
            stage.unlink(missing_ok=True)
    if not dest.is_file() or sha256_file(dest) != digest:
        raise FlowError('归档副本摘要不一致')
    os.chmod(dest, 0o444)
    if os.name == 'posix' and dest.stat().st_mode & 0o222:
        raise FlowError('归档副本只读权限回读失败')
    return dest


def preview_parse(path: Path, home: Path, parser_name: str | None = None,
                  *, entity_kind: str | None = None) -> tuple[P.Parser, dict]:
    parsers = P.load([home / 'parsers'], entity_kind=entity_kind)
    if parser_name:
        if parser_name not in parsers:
            raise FlowError(f'没有解析器{parser_name}；现有：{"、".join(sorted(parsers))}')
        parser = parsers[parser_name]
    else:
        parser = P.detect(path, parsers)
    return parser, P.parse_file(path, parser)


def _check_blocking_failures(parsed: dict, *, allow_warnings: bool = False) -> list[str]:
    """笔数、余额连续性、表头合计若显式失败且未允许忽略，阻断导入并报清原因。"""
    issues = []
    checks = parsed['checks']
    cc = checks['count_check']
    if cc and cc.get('ok') is False:
        issues.append(f'笔数核对失败：声明{cc.get("declared")}，解析{cc.get("parsed")}')
    bc = checks['balance_check']
    if bc and bc.get('checked', 0) > 0 and bc.get('breaks', 0) > 0:
        issues.append(f'银行余额不连续：断点{bc["breaks"]}处（首处{bc.get("first_breaks", [])[:3]}）')
    tc = checks['total_check']
    if isinstance(tc, dict):
        for direction, info in tc.items():
            if isinstance(info, dict) and info.get('ok') is False:
                issues.append(f'{direction}合计核对失败：声明{info.get("declared")}，解析{info.get("parsed")}')
    if issues and not allow_warnings:
        raise FlowError('；'.join(issues))
    return issues


def _import_snapshot(operation):
    @wraps(operation)
    def guarded(home, device, config, path, **options):
        lock = store.write_lock(home, device) if options.get('apply') else store.read_snapshot(home)
        with lock:
            return operation(home, device, config, path, **options)
    return guarded


def _commit_import(home, device, tables, event):
    with store.staging(home) as stage:
        changed = []
        for name, rows in tables.items():
            target = table_path(stage, name)
            write_csv(target, fields(name), rows)
            changed.append(target.relative_to(stage).as_posix())
        audit_name = 'audit_events.csv'
        if (home / audit_name).is_file():
            store.link_copy(home / audit_name, stage / audit_name)
        audit(stage, device, [event])
        store.commit_staged(home, stage, [*changed, audit_name], tx_id=f'import-{event["entity_id"]}')


@_import_snapshot
def import_file(home: Path, device: str, config: dict, path: Path, *, parser_name: str | None = None,
                holder: str = '', account: str = '', via: str = '本人发来', apply: bool = False,
                allow_check_fail: bool = False, source_kind: str = 'full_statement', period_basis: str = '',
                coverage_months=(), evidence_record: dict | None = None) -> dict:
    if not path.is_file():
        raise FlowError(f'文件不存在：{path}')
    holder = holder or config.get('owner', '')
    if source_kind == 'zero_month':
        source_kind, period_basis = 'full_statement', 'zero_month'
    if source_kind not in {'full_statement', 'partial_statement', 'fast_channel', 'receipt', 'manual', 'screenshot'}:
        raise FlowError('不支持的流水来源类型')
    single = source_kind in {'receipt', 'manual', 'screenshot'}
    if source_kind in {'full_statement', 'partial_statement'} and not (config.get('owner') or '').strip():
        raise FlowError('整份账单需要先配置本人身份')
    if holder in owner_names(config):
        holder = config.get('owner') or holder
    elif holder and not single:
        raise FlowError('仅接受其他持有人的单笔凭证')
    sha = sha256_file(path)
    months = coverage_months.split(';') if isinstance(coverage_months, str) and coverage_months else list(coverage_months or ())
    for m in months:
        if not re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', m):
            raise FlowError('覆盖月份须为YYYY-MM')
    if period_basis and period_basis not in ('inferred', 'declared', 'unknown', 'zero_month'):
        raise FlowError('不支持的账期依据')
    if period_basis == 'zero_month' and (not account or not months or source_kind != 'full_statement'):
        raise FlowError('零交易证明需要明确账户与月份')
    if period_basis == 'zero_month' or evidence_record is not None:
        if evidence_record is not None and (not (single or source_kind == 'fast_channel') or
                                            not account or not evidence_record.get('locator')):
            raise FlowError('单笔凭证须指定账户、原件定位和来源类型')
        records = []
        if evidence_record is not None:
            from .store import fmt_money, iso, parse_time
            allowed = {'locator', 'occurred_at', 'time_basis', 'direction', 'amount', 'currency', 'description',
                       'channel', 'counterparty', 'funding_text', 'txn_ref', 'bank_ref', 'kind', 'status', 'note'}
            if set(evidence_record) - allowed:
                raise FlowError('单笔材料包含不支持的字段')
            if holder != config.get('owner') and path.suffix.lower() in ('.csv', '.xlsx', '.xlsm', '.pdf'):
                head = P.head_text(path)
                if path.suffix.lower() != '.pdf' or any(p.detect(path, head)
                                                        for p in P.load([home / 'parsers']).values()):
                    raise FlowError('账单须通过解析器核实单笔交易，不能用手录字段跳过核对')
            r = {k: str(evidence_record.get(k, '')) for k in allowed}
            when, amount = parse_time(r['occurred_at']), money(r['amount'])
            if not when or amount is None or amount < 0 or r['direction'] not in ('支出', '收入', '不计收支'):
                raise FlowError('单笔凭证需要有效日期、方向与金额')
            r.update(occurred_at=iso(when), amount=fmt_money(amount), currency=r['currency'] or 'CNY')
            for k in ('funding_text', 'counterparty', 'description', 'note'):
                r[k] = mask_digits(r[k])
            records.append(r)
        channel = '零交易证明'
        if records:
            channel = records[0]['channel'] or '单笔凭证'
            if channel in ('.', '..') or not re.fullmatch(r'[\w .-]+', channel):
                raise FlowError('渠道名称不能包含路径分隔符或控制字符')
        parser = SimpleNamespace(name='evidence', version='1', channel=channel, kind='凭证', entity_kind='flow')
        parsed = dict(records=records, skipped={}, period_start='', period_end='', checks=dict.fromkeys(
            ('count_check', 'balance_check', 'total_check')))
    else:
        parser, parsed = preview_parse(path, home, parser_name, entity_kind='flow')
    if parser.entity_kind == 'order':
        if single:
            raise FlowError('订单导出不能作为单笔交易凭证')
        return import_order_file(home, device, config, path, parser_name=parser.name,
                                 buyer=holder, via=via, apply=apply)
    if single and (len(parsed['records']) != 1 or any(parsed['skipped'].values())):
        raise FlowError('单笔凭证只能包含一笔交易')
    if period_basis == 'declared' and not months and parsed.get('period_basis') != 'declared':
        raise FlowError('声明覆盖需要表头声明账期或显式月份')
    basis = period_basis or ('declared' if months else parsed.get('period_basis'))
    basis = basis or ('inferred' if parsed['records'] else 'unknown')
    check_issues = _check_blocking_failures(parsed, allow_warnings=allow_check_fail)
    accounts = read_csv(table_path(home, 'accounts'), fields('accounts'))
    original_accounts = list(accounts)
    stmt = parsed.get('statement_account')
    if not account and stmt and stmt.get('code'):  # 银行明细：按表头卡号尾号对到账户，没有就登记
        same = [r['account_id'] for r in accounts
                if r.get('holder') == holder and r['account_id'].split('-')[1:2] == [stmt['code']] and r.get('tail4') == stmt['tail4']]
        if len(same) > 1:
            raise FlowError(f'{stmt["institution"]}尾号{stmt["tail4"]}对上多个账户{same}；用--account指定')
        if same:
            account = same[0]
        else:
            kind_code = {'借记卡': 'DEBIT', '信用卡': 'CREDIT'}.get(stmt['kind'], 'CARD')
            account = f'ACC-{stmt["code"]}-{kind_code}-{stmt["tail4"]}'
            if any(r['account_id'] == account for r in accounts):
                raise FlowError('表头尾号与另一持有人账户冲突')
            row = new_account(account, kind=stmt['kind'], institution=stmt['institution'], holder=holder,
                              tail4=stmt['tail4'], evidence=f'{parser.name}明细表头')
            accounts = accounts + [row]
    if not account:  # 本人账单里的付款方式自动补登为该人的账户
        extra = auto_accounts([r['funding_text'] for r in parsed['records']], holder, accounts,
                              f'{parser.name}账单付款方式', channel=parser.channel)
        accounts += extra
    known = {r['account_id'] for r in accounts}
    if account and account not in known:
        raise FlowError(f'账户{account}未登记；先在accounts.csv登记或运行accounts --apply')
    if account and any(r['account_id'] == account and r.get('holder') != holder for r in accounts):
        raise FlowError('账户持有人不符')
    if sha256_file(path) != sha:
        raise FlowError('解析期间来源内容发生变化，请重试')
    sources = read_csv(table_path(home, 'flow_sources'), fields('flow_sources'))
    source_id = stable_id('SRC', sha)
    flows = read_csv(table_path(home, 'flow_records'), fields('flow_records'))
    by_id = {f['flow_id']: f for f in flows}
    strong_index, by_location = {}, {}
    weak_by_key, source_sequences = {}, defaultdict(Counter)
    for f in flows:
        refs = f.get('source_refs') or f['source_id'] + '@' + f['locator']
        for ref in refs.split(';'):
            by_location[ref] = f
        key = _strong(f['channel'], f, f['account_id'])
        if key:
            strong_index.setdefault(key, []).append(f)
        else:
            weak = flow_key(f['channel'], f, f['account_id'], source_sequences[f['source_id']])
            weak_by_key[weak] = f
    seen: Counter = Counter()
    new, duplicate, unknown_accounts, backfilled = [], 0, Counter(), 0
    review = []
    candidates_to_import = chain(((r, False) for r in parsed['records']),
                                 ((r, True) for r in parsed.get('skipped_revisions', [])))
    for record, skipped in candidates_to_import:
        record = {**record, 'holder': holder}
        acc = account or resolve(record['funding_text'], holder, accounts, channel=parser.channel,
                                 direction=record['direction'], kind=record['kind'])
        if not acc or acc not in known:
            unknown_accounts[mask_digits(record['funding_text']) or '未识别'] += 1
        key = _strong(parser.channel, record, acc)
        if skipped and key not in strong_index:
            continue
        flow_id = flow_key(parser.channel, record, acc, seen)
        candidates = strong_index.get(key, [])
        ref = source_id + '@' + record['locator']
        if len(candidates) > 1 and ref not in by_location:
            raise FlowError('同一强号有多条历史流水，请先核对其引用')
        old = by_location.get(ref) or (candidates[0] if candidates else by_id.get(flow_id) or weak_by_key.get(flow_id))
        if old and old['holder'] != holder:
            flow_id = stable_id('FL', flow_id, holder)
            old = by_id.get(flow_id)
        if old is not None:
            duplicate += int(not skipped)
            by_location[ref] = old
            refs = old.get('source_refs') or old['source_id'] + '@' + old['locator']
            old['source_refs'] = ';'.join(dict.fromkeys([*refs.split(';'), ref]))
            differences = [k for k in ('amount', 'currency', 'direction', 'kind', 'status')
                           if old.get(k) and record.get(k) and old[k] != record[k]]
            if 'amount' in differences and money(old['amount']) == money(record['amount']):
                differences.remove('amount')
            if key and differences:
                status = 'revised' if differences == ['status'] else 'conflict'
                if old.get('revision_status') != 'conflict':
                    old['revision_status'] = status
                review.append(dict(flow_id=old['flow_id'], source_ref=ref, fields=differences,
                                   existing={k: old[k] for k in differences},
                                   incoming={k: record[k] for k in differences}))
            for k in ('bank_ref', 'txn_ref', 'merchant_order_ref', 'platform_order_ref', 'description',
                      'counterparty', 'note', 'status', 'balance_after'):
                if not old.get(k) and record.get(k):
                    old[k] = record[k]
                    backfilled += 1
            continue
        row = {k: record.get(k, '') for k in fields('flow_records')}
        row.update(flow_id=flow_id, source_id=source_id, holder=holder, account_id=acc,
                   channel=parser.channel, source_refs=ref, revision_status='')
        new.append(row)
        by_id[flow_id] = row
        if key:
            strong_index[key] = [row]
    dates = sorted(r['occurred_at'][:10] for r in parsed['records'])
    summary = {'file': str(path), 'sha256': sha, 'parser': parser.name, 'parser_version': parser.version,
               'channel': parser.channel, 'holder': holder, 'rows': len(parsed['records']), 'new': len(new),
               'duplicate': duplicate, 'backfilled_fields': backfilled, 'skipped': parsed['skipped'],
               'period': [parsed['period_start'] or (dates[0] if dates else ''),
                          parsed['period_end'] or (dates[-1] if dates else '')],
               'unknown_accounts': dict(unknown_accounts), 'already_registered': source_id in {s['source_id'] for s in sources},
               'checks': parsed['checks'], 'pending_review': review,
               'check_issues': check_issues, 'account': account, 'applied': False}
    source_account = account or ';'.join(wallet_accounts(accounts, parser.channel, holder))
    if source_kind == 'full_statement' and parser.channel in ('微信支付', '支付宝'):
        source_account = ';'.join(wallet_accounts(accounts, parser.channel, holder))
    if not source_account and parser.channel not in ('微信支付', '支付宝'):
        resolved = {r['account_id'] for ref, r in by_location.items() if ref.startswith(source_id + '@')}
        resolved.update(r['account_id'] for r in new)
        if len(resolved) == 1:
            source_account = resolved.pop()
    source_kind = 'fast_channel' if source_kind == 'screenshot' else source_kind
    metadata = dict(account_id=source_account, period_basis=basis, source_kind=source_kind,
                    coverage_months=';'.join(sorted(set(months))))
    summary.update(metadata)
    previous = next((s for s in sources if s['source_id'] == source_id), {})
    if previous and basis == 'zero_month' and previous.get('rows') not in ('0', '', None):
        raise FlowError('已登记有交易的原件不能改作零交易证明')
    if previous and (previous['holder'] != holder or any(previous.get(k) and previous[k] != v
                                                         for k, v in metadata.items())):
        raise FlowError('同一原件已按其他来源信息登记')
    if not apply:
        summary['sample'] = new[:5]
        return summary
    month = (summary['period'][1] or summary['period'][0] or now()[:10])[:7].replace('-', '')
    stored = home / '原件' / parser.channel / month / f'{sha[:8]}_{path.name}'
    registered = next((s for s in sources if s['source_id'] == source_id), {})
    stored = _archive(home, path, registered.get('file') or stored.relative_to(home), sha)
    tables = {}
    if original_accounts != accounts:
        tables['accounts'] = accounts
    if previous and any(not previous.get(k) and value for k, value in metadata.items()):
        previous.update(metadata)
        tables['flow_sources'] = sources
    if not summary['already_registered']:
        sources.append({'source_id': source_id, 'channel': parser.channel, 'parser': parser.name,
                        'parser_version': parser.version, 'holder': holder, 'kind': parser.kind,
                        'period_start': summary['period'][0], 'period_end': summary['period'][1],
                        'obtained_at': now(), 'obtained_via': via, 'file': str(stored.relative_to(home)),
                        'sha256': sha, 'bytes': str(path.stat().st_size), 'rows': str(len(parsed['records'])),
                        'skipped': ';'.join(f'{k}:{v}' for k, v in parsed['skipped'].items()),
                        **metadata, 'status': '已导入', 'note': f'整份属于{source_account}' if source_account else ''})
        tables['flow_sources'] = sources
    tables['flow_records'] = flows + new
    _commit_import(home, device, tables, {'entity_type': 'flow_source', 'entity_id': source_id, 'event': 'import',
                          'evidence': str(stored.relative_to(home)),
                          'note': f'新增{len(new)}条，重复{duplicate}条，过滤{sum(parsed["skipped"].values())}条'})
    summary['applied'] = True
    summary['receipt'] = str(receipt(home, 'import', summary))
    return summary


@_import_snapshot
def import_order_file(home: Path, device: str, config: dict, path: Path, *, parser_name: str | None = None,
                      buyer: str = '', via: str = '平台导出', apply: bool = False) -> dict:
    """导入平台订单与商品行项进orders.csv与order_items.csv，按order_id/item_id幂等去重。"""
    if not path.is_file():
        raise FlowError(f'订单文件不存在：{path}')
    buyer = buyer or config.get('owner', '')
    if buyer and buyer not in owner_names(config):
        raise FlowError('仅接受本人的整份订单导出')
    sha = sha256_file(path)
    parser, parsed = preview_parse(path, home, parser_name, entity_kind='order')
    if sha256_file(path) != sha:
        raise FlowError('解析期间来源内容发生变化，请重试')
    source_id = stable_id('SRC', sha)
    sources = read_csv(table_path(home, 'flow_sources'), fields('flow_sources'))
    existing_orders = read_csv(table_path(home, 'orders'), fields('orders'))
    existing_items = read_csv(table_path(home, 'order_items'), fields('order_items'))
    order_ids = {o['order_id'] for o in existing_orders}
    item_ids = {i['item_id'] for i in existing_items}
    new_orders, dup_orders = [], 0
    for o in parsed['orders']:
        if o['order_id'] in order_ids:
            dup_orders += 1
            continue
        row = {k: o.get(k, '') for k in fields('orders')}
        row.update({'source_id': source_id, 'buyer': buyer})
        new_orders.append(row)
        order_ids.add(o['order_id'])
    new_items, dup_items = [], 0
    for it in parsed['items']:
        if it['item_id'] in item_ids:
            dup_items += 1
            continue
        new_items.append({k: it.get(k, '') for k in fields('order_items')})
        item_ids.add(it['item_id'])
    summary = {
        'file': str(path), 'sha256': sha, 'parser': parser.name, 'parser_version': parser.version,
        'entity_kind': 'order', 'platform': parser.channel, 'buyer': buyer,
        'orders': len(parsed['orders']), 'new_orders': len(new_orders), 'duplicate_orders': dup_orders,
        'items': len(parsed['items']), 'new_items': len(new_items), 'duplicate_items': dup_items,
        'skipped': parsed['skipped'], 'period': [parsed['period_start'], parsed['period_end']],
        'already_registered': source_id in {s['source_id'] for s in sources}, 'applied': False,
    }
    if not apply:
        summary['sample'] = new_orders[:5]
        return summary
    month = (summary['period'][1] or summary['period'][0] or now()[:10])[:7].replace('-', '')
    stored = home / '原件' / '订单' / parser.channel / month / f'{sha[:8]}_{path.name}'
    registered = next((s for s in sources if s['source_id'] == source_id), {})
    stored = _archive(home, path, registered.get('file') or stored.relative_to(home), sha)
    tables = {}
    if not summary['already_registered']:
        sources.append({'source_id': source_id, 'channel': parser.channel, 'parser': parser.name,
                        'parser_version': parser.version, 'holder': buyer, 'kind': '平台订单',
                        'period_start': summary['period'][0], 'period_end': summary['period'][1],
                        'obtained_at': now(), 'obtained_via': via, 'file': str(stored.relative_to(home)),
                        'sha256': sha, 'bytes': str(path.stat().st_size), 'rows': str(len(parsed['orders'])),
                        'skipped': ';'.join(f'{k}:{v}' for k, v in parsed['skipped'].items()),
                        'source_kind': 'order_export', 'period_basis': 'inferred',
                        'status': '已导入', 'note': f'订单{len(new_orders)}单、行项{len(new_items)}条'})
        tables['flow_sources'] = sources
    tables['orders'] = existing_orders + new_orders
    tables['order_items'] = existing_items + new_items
    _commit_import(home, device, tables, {'entity_type': 'order_source', 'entity_id': source_id, 'event': 'import_orders',
                          'evidence': str(stored.relative_to(home)),
                          'note': f'新增{len(new_orders)}单/{len(new_items)}行项，重复{dup_orders}单'})
    summary['applied'] = True
    summary['receipt'] = str(receipt(home, 'import_orders', summary))
    return summary
