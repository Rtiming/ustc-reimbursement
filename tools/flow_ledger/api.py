"""对外函数：命令行、以后接assistant.py/MCP都调这里，参数和返回都是普通dict。

分层（自下而上，只依赖下层）：
  store/schema  存储、配置、进程/设备双层锁与表结构
  parsers       采集：账单解析、平台订单与行项解析、EML附件提取
  importer      导入原件为流水或平台订单
  ledgers       正本只读适配（台账、案件、学校回执）
  people        人员维度
  link          归并：资金腿消重、退款关联、流水→台账、平台订单→流水
  classify      财务/报销分类：声明式规则
  taxonomy      正交消费类目与商户归一
  resolve       人工核对结论与决策持久化（refresh不覆盖）
  school        学校单据快照与状态映射
  chain         全链：报销单总表、费用明细总表、守恒到账、应收往来、追溯
  db            本地派生SQLite索引与白名单只读视图
  crosscheck    四源跨源漏报与重复核查
  analytics     个人净消费分析、XLSX与离线看板
  report        全链报销报告输出
  pipeline      端到端自动化巡检流水线
  api/cli       入口
"""
from __future__ import annotations

import json
import hashlib
import os
import sqlite3
import tempfile
import uuid
import zipfile
from time import perf_counter
import re
from contextlib import closing, nullcontext
from decimal import Decimal
from functools import wraps
from pathlib import Path

from . import store
from .coverage import compute_coverage
from .insights import cutoff_date
from . import accounts as A
from . import analytics as AN
from . import chain as C
from . import check as K
from . import classify as CL
from . import crosscheck as CC
from . import db as DB
from . import importer as I
from . import ledgers as G
from . import link as L
from . import parsers as P
from . import people as PE
from . import report as R
from . import school as S
from . import taxonomy as TX
from .schema import CORE_TABLES, EXT_TABLES, fields, path as table_path
from .store import (CONFIG_SCHEMA, FlowError, audit as log_event, load_config, load_profile, read_csv, receipt, write_csv,
                    write_json, write_lock, write_text)


def _read(fn):
    @wraps(fn)
    def guarded(ctx, *args, **kwargs):
        with store.read_snapshot(ctx['home']):
            return fn(ctx, *args, **kwargs)
    return guarded


def context(profile_path: str | None = None) -> dict:
    profile = load_profile(Path(profile_path) if profile_path else None)
    home = profile['flow_home']
    return {'profile': profile, 'home': home, 'config': load_config(home), 'device': profile['device']}


def init(ctx: dict, owner: str = '', apply: bool = False) -> dict:
    home, profile = ctx['home'], ctx['profile']
    accounts_map = {}
    for rec in S.read_snapshot_receipts(profile, use_cache=apply):
        for row in rec['rows']:
            info = row.get('t.real_info', '') or ''
            m = re.match(r'([A-Z]{2}\d+)-(.+)', info)
            if m and m.group(1) == rec['account']:
                accounts_map[m.group(1)] = m.group(2)
    config = ctx['config'] if (home / 'config.json').is_file() else {
        'schema': CONFIG_SCHEMA, 'owner': owner, 'owner_aliases': ['本人'], 'school_accounts': accounts_map,
        'members': [], 'bank_wallet_counterparties': ['财付通', '支付宝', '京东支付', '网银在线', '银联']}
    if owner:
        config['owner'] = owner
    config['school_accounts'] = {**accounts_map, **config.get('school_accounts', {})}
    plan = {'home': str(home), 'config': config, 'exists': home.is_dir(), 'applied': False}
    if not apply:
        return plan
    with write_lock(home, ctx['device']):
        (home / 'parsers').mkdir(exist_ok=True)
        write_json(home / 'config.json', config)
        if not (home / 'rules.local.json').is_file():
            write_json(home / 'rules.local.json', {'schema': CL.RULES_SCHEMA, 'version': '1', 'classify': [],
                                                   'merchants': [], 'school_names': [], 'ecommerce_names': []})
        if not (home / 'taxonomy.local.json').is_file():
            write_json(home / 'taxonomy.local.json', {'schema': TX.TAXONOMY_SCHEMA, 'version': '1',
                                                      'merchant_aliases': [], 'rules': []})
        for name in CORE_TABLES + EXT_TABLES:
            if not table_path(home, name).is_file():
                write_csv(table_path(home, name), fields(name), [])
        readme = home / 'README.md'
        if not readme.is_file():
            write_text(readme, README)
        log_event(home, ctx['device'], [{'entity_type': 'flow_home', 'entity_id': str(home), 'event': 'init',
                                     'note': f'owner={config["owner"]}'}])
    ctx['config'] = config
    plan['applied'] = True
    return plan


def build_accounts(ctx: dict, apply: bool = False) -> dict:
    if apply:
        with write_lock(ctx['home'], ctx['device']):
            view = G.load_all(ctx['profile'], ctx['config'])
            existing = read_csv(table_path(ctx['home'], 'accounts'), fields('accounts'))
            rows, issues = A.build_accounts(view, existing)
            added = [r['account_id'] for r in rows if r['account_id'] not in {e['account_id'] for e in existing}]
            write_csv(table_path(ctx['home'], 'accounts'), fields('accounts'), rows)
            log_event(ctx['home'], ctx['device'], [{'entity_type': 'accounts', 'entity_id': 'accounts.csv',
                                                'event': 'build', 'note': f'新增{len(added)}个账户'}])
            return {'accounts': len(rows), 'added': added, 'issues': issues, 'applied': True}
    view = G.load_all(ctx['profile'], ctx['config'])
    existing = read_csv(table_path(ctx['home'], 'accounts'), fields('accounts'))
    rows, issues = A.build_accounts(view, existing)
    added = [r['account_id'] for r in rows if r['account_id'] not in {e['account_id'] for e in existing}]
    return {'accounts': len(rows), 'added': added, 'issues': issues, 'applied': False, 'preview': rows}


def add_account(ctx: dict, account_id: str, *, kind: str, institution: str, holder: str, tail4: str = '',
                aliases: str = '', note: str = '', replace: str = '') -> dict:
    """手工登记一个账户；--replace把旧ID（如判错类型的）换成新ID，别名并过来。"""
    with write_lock(ctx['home'], ctx['device']):
        path = table_path(ctx['home'], 'accounts')
        rows = read_csv(path, fields('accounts'))
        if any(r['account_id'] == account_id for r in rows):
            raise FlowError(f'{account_id}已登记')
        try:
            row = A.new_account(account_id, kind=kind, institution=institution, holder=holder, tail4=tail4,
                                aliases=aliases, evidence='手工登记', note=note)
        except ValueError as exc:
            raise FlowError(str(exc)) from exc
        if replace:
            old = next((r for r in rows if r['account_id'] == replace), None)
            if not old:
                raise FlowError(f'没有要替换的{replace}')
            row['aliases'] = '；'.join(sorted(set(filter(None, (old.get('aliases', '') + '；' + aliases).split('；')))))
            return A.migrate_account_id(ctx['home'], replace, account_id, replacement=row,
                                        device=ctx['device'], apply=True)['account']
        write_csv(path, fields('accounts'), rows + [row])
        log_event(ctx['home'], ctx['device'], [{'entity_type': 'account', 'entity_id': account_id, 'event': 'add',
                                            'note': f'替换{replace}' if replace else ''}])
    return row


def list_parsers(ctx: dict) -> list[dict]:
    return [{'name': p.name, 'version': p.version, 'channel': p.channel, 'kind': p.kind,
             'entity_kind': p.entity_kind, 'maturity': p.maturity, 'origin': p.origin}
            for p in P.load([ctx['home'] / 'parsers']).values()]


parsers_list = list_parsers


def parse_preview(ctx: dict, path=None, parser_name=None, *, file=None, parser=None) -> dict:
    p, parsed = I.preview_parse(Path(path or file), ctx['home'], parser_name or parser)
    if p.entity_kind == 'order':
        return {'parser': p.name, 'entity_kind': 'order', 'channel': p.channel, 'maturity': p.maturity,
                'checks': parsed.get('checks', {}), 'orders': len(parsed['orders']), 'items': len(parsed['items']), 'skipped': parsed['skipped'],
                'period': [parsed['period_start'], parsed['period_end']], 'sample': parsed['orders'][:5]}
    return {'parser': p.name, 'entity_kind': 'flow', 'channel': p.channel, 'maturity': p.maturity,
            'rows': len(parsed['records']), 'skipped': parsed['skipped'], 'checks': parsed.get('checks', {}),
            'period': [parsed['period_start'], parsed['period_end']], 'sample': parsed['records'][:5]}


def import_file(ctx: dict, file: str, *, parser=None, holder='', account='', via='本人发来', apply=False,
                take_lock=False, allow_check_fail=False, source_kind='full_statement', period_basis='',
                coverage_months=(), evidence_record=None) -> dict:
    with write_lock(ctx['home'], ctx['device'], take_lock) if apply else nullcontext():
        return I.import_file(ctx['home'], ctx['device'], ctx['config'], Path(file), parser_name=parser,
                             holder=holder, account=account, via=via, apply=apply, allow_check_fail=allow_check_fail,
                             source_kind=source_kind, period_basis=period_basis, coverage_months=coverage_months,
                             evidence_record=evidence_record)


def import_order_file(ctx: dict, file: str, *, parser=None, buyer='', via='平台导出', apply=False,
                      take_lock=False) -> dict:
    if apply:
        with write_lock(ctx['home'], ctx['device'], take_lock):
            return I.import_order_file(ctx['home'], ctx['device'], ctx['config'], Path(file), parser_name=parser,
                                       buyer=buyer, via=via, apply=True)
    return I.import_order_file(ctx['home'], ctx['device'], ctx['config'], Path(file), parser_name=parser,
                               buyer=buyer, via=via, apply=False)


def extract_eml(ctx: dict, eml_file: str, out_dir: str) -> dict:
    from .parsers.eml import extract_eml_attachments
    files = extract_eml_attachments(Path(eml_file), Path(out_dir))
    if ctx['home'].is_dir() and files:
        with write_lock(ctx['home'], ctx['device']):
            log_event(ctx['home'], ctx['device'], [{'entity_type': 'eml', 'entity_id': Path(eml_file).name,
                                                'event': 'extract',
                                                'evidence': '；'.join(f['sha256'][:12] for f in files),
                                                'note': f'提取{len(files)}个附件'}])
    return {'eml': eml_file, 'out_dir': out_dir, 'count': len(files), 'files': files}


def unlock_archive(ctx: dict, archive: str, out_dir: str, password: str) -> dict:
    """解开加密压缩包到指定目录（原包不动，解出的文件设只读）；解压码不记录。"""
    from . import unlock as U
    receipts = U.unlock(Path(archive), Path(out_dir), password)
    with write_lock(ctx['home'], ctx['device']):
        log_event(ctx['home'], ctx['device'], [{'entity_type': 'archive', 'entity_id': Path(archive).name, 'event': 'unlock',
                                            'evidence': '；'.join(r['sha256'][:12] for r in receipts),
                                            'note': f'解出{len(receipts)}个文件'}])
    return {'archive': archive, 'files': receipts}


def intake_mail(ctx: dict, batch: str, since: str, keywords: list[str] | None = None, apply: bool = False) -> dict:
    """从邮件归档取账单附件进收件批次（默认只列出将要取的）。"""
    from . import intake as N
    folder = store.safe_child_path(ctx['home'] / '收件', batch, label='批次名')
    items = N.mail_list(ctx['config'], since, keywords)
    if apply:
        with write_lock(ctx['home'], ctx['device']):
            out = N.mail_fetch(ctx['config'], folder, items, True)
            if out['files']:
                log_event(ctx['home'], ctx['device'], [{'entity_type': 'intake', 'entity_id': batch, 'event': 'mail_fetch',
                                                    'note': f'取回{len(out["files"])}个附件'}])
            return out
    return N.mail_fetch(ctx['config'], folder, items, False)


def intake_register(ctx: dict, batch: str, files: list[str], via: str) -> dict:
    from . import intake as N
    with write_lock(ctx['home'], ctx['device']):
        return N.register(store.safe_child_path(ctx['home'] / '收件', batch, label='批次名'), [Path(f) for f in files], via)


def intake_status(ctx: dict, batch: str, *, apply=False) -> dict:
    from . import intake as N
    with write_lock(ctx['home'], ctx['device']) if apply else store.read_snapshot(ctx['home']):
        imported = {s['sha256'] for s in read_csv(table_path(ctx['home'], 'flow_sources'), fields('flow_sources'))}
        return N.status(store.safe_child_path(ctx['home'] / '收件', batch, label='批次名'), imported, write=apply)


def intake_import(ctx: dict, batch: str, holder: str = '', apply: bool = False) -> dict:
    """整批导入：自动区分账单流水与平台订单逐份导入；同一笔重复只记一次；认不出的列出来。"""
    from . import intake as N
    folder = store.safe_child_path(ctx['home'] / '收件', batch, label='批次名')
    if not folder.is_dir():
        raise FlowError(f'没有这个收件批次：{folder}')

    def _run():
        parsers = P.load([ctx['home'] / 'parsers'])
        results, unknown = [], []
        for path in N.batch_files(folder):
            try:
                parser = P.detect(path, parsers)
            except FlowError as exc:
                unknown.append({'file': str(path.relative_to(folder)), 'reason': str(exc)})
                continue
            via = '邮件附件' if '解压' in path.parts or '邮件附件' in path.parts else '手机下载'
            try:
                if parser.entity_kind == 'order':
                    out = I.import_order_file(ctx['home'], ctx['device'], ctx['config'], path,
                                              parser_name=parser.name, buyer=holder, via=via, apply=apply)
                    results.append({'file': str(path.relative_to(folder)), 'parser': parser.name, 'entity_kind': 'order',
                                    'rows': out['orders'], 'new': out['new_orders'], 'duplicate': out['duplicate_orders'],
                                    'items_new': out['new_items'], 'period': out['period'], 'skipped': out['skipped']})
                else:
                    out = I.import_file(ctx['home'], ctx['device'], ctx['config'], path, parser_name=parser.name,
                                        holder=holder, via=via, apply=apply)
                    results.append({'file': str(path.relative_to(folder)), 'parser': parser.name, 'entity_kind': 'flow',
                                    'rows': out['rows'], 'new': out['new'], 'duplicate': out['duplicate'],
                                    'period': out['period'], 'skipped': out['skipped'],
                                    'unknown_accounts': out['unknown_accounts'], 'checks': out.get('checks', {})})
            except FlowError as exc:
                unknown.append({'file': str(path.relative_to(folder)), 'parser': parser.name, 'reason': str(exc)})
                continue
        return {'batch': batch, 'files': results, 'unrecognized': unknown, 'applied': apply,
                'new_total': sum(r['new'] for r in results)}

    if apply:
        with write_lock(ctx['home'], ctx['device']):
            return _run()
    return _run()


@_read
def build_state(ctx: dict, *, use_cache=True, allow_cache_write=False, as_of=None) -> dict:
    """读全部正本和流水处，做归并、分类、消费类目、订单关联、学校快照、到账和三层视图；不写盘。"""
    home, profile = ctx['home'], ctx['profile']
    config = load_config(home) if (home / 'config.json').is_file() else ctx['config']
    as_of = cutoff_date(as_of)
    generation_id = ctx.get('_generation_id')
    if generation_id is None:
        manifest = store.generation(home)
        generation_id = ''
        if manifest.get('as_of') == as_of and (store._pending(home) or
                _digest(_inputs(ctx, as_of)) == manifest.get('input_digest')):
            generation_id = manifest['generation_id']
    view = G.load_all(profile, config)
    accounts = read_csv(table_path(home, 'accounts'), fields('accounts'))
    sources = read_csv(table_path(home, 'flow_sources'), fields('flow_sources'))
    flows = read_csv(table_path(home, 'flow_records'), fields('flow_records'))
    links = read_csv(table_path(home, 'flow_links'), fields('flow_links'))
    orders = read_csv(table_path(home, 'orders'), fields('orders'))
    order_items = read_csv(table_path(home, 'order_items'), fields('order_items'))
    order_links_old = read_csv(table_path(home, 'order_links'), fields('order_links'))
    decisions = read_csv(table_path(home, 'decisions'), fields('decisions'))
    rules = CL.load_rules(home)
    taxonomy = TX.load_taxonomy(home)
    school_cache = store.snapshot_path(home / '.local/school_receipts_cache.json')
    school_rows, school_stats = S.build(profile, use_cache=use_cache, cases=view['cases'],
                                       cache_dir=ctx.get('_school_cache_dir', school_cache.parent), allow_cache_write=allow_cache_write)

    linked = L.run(flows, links, view, accounts, config, decisions=decisions)
    order_links, order_queue = L.link_orders(orders, flows, order_links_old)
    classified = CL.run(flows, linked['links'], view, config, rules)
    tax_stats = TX.run(flows, taxonomy, orders=orders, order_items=order_items, order_links=order_links)
    settlements, allocations, inflow_report = C.settle_with_allocations(school_rows, view['cases'], flows,
                           read_csv(table_path(home, 'settlements'), fields('settlements')), config, rules)
    ix = C.Index(view, school_rows, flows, linked['links'], settlements, accounts, config)
    items = C.build_items(ix, rules)
    claims = C.build_claims(ix, items, rules)
    receivables = C.build_receivables(items, settlements, flows, config, allocations=allocations)
    unmatched = L.ledger_payments_without_flow(view, linked['links'], flows, accounts, config, sources=sources, as_of=as_of)
    return {
        'as_of': as_of, 'config': config, 'generation_id': generation_id,
        'coverage': compute_coverage(accounts, sources, flows, as_of=as_of),
        'settlement_allocations': allocations, 'school_inflows': inflow_report['rows'],
        'school_inflow_report': inflow_report, 'post_reimb_refunds': L.post_reimb_refunds(flows, linked['links'], items, claims),
        'home': home, 'view': view, 'accounts': accounts, 'sources': sources, 'flows': flows, 'links': linked['links'],
        'fetch_cycles': read_csv(table_path(home, 'fetch_cycles'), fields('fetch_cycles')),
        'orders': orders, 'order_items': order_items, 'order_links': order_links, 'decisions': decisions,
        'rules': rules, 'school_rows': school_rows, 'school_stats': school_stats, 'settlements': settlements,
        'items': items, 'claims': claims, 'receivables': receivables, 'people': PE.build(view, school_rows, config),
        'extra': {'queue': linked['queue'] + order_queue, 'unmatched_payments': unmatched,
                  'report_classes': rules.get('report_classes', []), 'receivables': receivables},
        'stats': {
            'link': {k: v for k, v in linked.items() if k not in {'links', 'queue'}},
            'order_links': len(order_links),
            'classify': classified,
            'taxonomy': tax_stats,
            'school': school_stats,
            'homes': view['homes'],
            'cases': len(view['cases']),
        },
    }


DERIVED = {'flow_records': 'flows', 'flow_links': 'links', 'order_links': 'order_links',
           'settlements': 'settlements', 'settlement_allocations': 'settlement_allocations',
           'school_inflows': 'school_inflows', 'school_claims': 'school_rows'}
REPORT_FILES = ('费用明细总表.csv', '报销单总表.csv', '应收与成员往来.csv', '费用明细总表.xlsx',
                '报销单总表.xlsx', '应收与成员往来.xlsx', '待处理与汇总.md', '个人消费分析.md',
                '个人消费分析.xlsx', '个人财务与报销看板.html')


def _inputs(ctx, cutoff):
    home, profile = ctx['home'], ctx['profile']
    root = profile['reimbursement_root']
    paths = set(home.glob('*.csv')) | set(home.glob('*.json')) - {home / '.writer-lock.json'}
    paths.update((home / 'parsers').glob('*.json'))
    paths.update(p for p in (home / '原件').rglob('*') if p.is_file())
    sources = read_csv(table_path(home, 'flow_sources'))
    for src in sources:
        if src.get('file'):
            paths.add(home / src['file'])
    ledger_stamps = {}
    for _, ledger in G.ledger_homes(profile):
        for file in (*ledger.glob('*.csv'), *ledger.glob('*.json')):
            paths.add(file)
            stat = file.stat()
            ledger_stamps[str(file)] = (stat.st_size, stat.st_mtime_ns)
    for name in ('case.json', 'form.json', 'state.json'):
        paths.update((root / 'cases').glob('*/' + name))
    paths.update(Path(__file__).parent.rglob('*.py'))
    paths.update([store.REPO / 'tools/simple_xlsx.py', store.REPO / 'data/flow_rules.json',
                  store.REPO / 'data/spend_taxonomy.json'])
    paths.update((store.REPO / 'data/flow_parsers').glob('*.json'))
    values = {str(path): store.sha256_file(path) if path.is_file() else None for path in paths}
    # Source permission changes also affect the audit result.
    values['source_modes'] = sorted((str(home / src['file']), (home / src['file']).stat().st_mode)
                                    for src in sources if src.get('file') and (home / src['file']).is_file())
    # Job outputs may contain hundreds of MB. Identity, size and both timestamps
    # cover replacement, in-place edits and edits with a preserved mtime.
    jobs = []
    for path in G._job_files(root / '.local/assistant_jobs'):
        try:
            st = os.stat(path)
        except FileNotFoundError:
            continue
        jobs.append((path, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    values['ledger_stamps'] = ledger_stamps
    values['cases'] = sorted(p.name for p in (root / 'cases').glob('*') if p.is_dir())
    values['jobs'] = hashlib.sha256(repr(sorted(jobs)).encode()).hexdigest()
    values['profile'] = json.dumps(profile, sort_keys=True, default=str)
    values['as_of'] = cutoff
    return values


def _digest(values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _output_paths(home):
    paths = {name: table_path(home, name).name for name in DERIVED}
    paths.update({name: '报告/' + name for name in REPORT_FILES})
    return dict(paths, ledger_db='.local/ledger.db')


def _valid_generation(home, manifest, inputs):
    if (manifest.get('schema') != 'flow-generation.v1' or not isinstance(manifest.get('outputs'), dict)
            or not isinstance(manifest.get('summary'), dict) or not manifest.get('generation_id')
            or manifest['summary'].get('generation_id') != manifest['generation_id']
            or manifest.get('input_digest') != _digest(inputs)):
        return False
    for name, rel in _output_paths(home).items():
        record = manifest.get('outputs', {}).get(name, {})
        file = home / rel
        if not isinstance(record, dict) or record.get('path') != rel or not file.is_file():
            return False
        sha = inputs.get(str(file)) or store.sha256_file(file)
        if record.get('sha256') != sha:
            return False
    if not DB._matches_metadata(home, manifest, inputs['as_of']):
        return False
    idx_rec = manifest.get('outputs', {}).get('search_index_db')
    idx_file = home / '.local/search_index.db'
    if isinstance(idx_rec, dict):
        rel = idx_rec.get('path', '.local/search_index.db')
        target = home / rel
        if not target.is_file() or (idx_rec.get('sha256') and store.sha256_file(target) != idx_rec['sha256']):
            return False
        try:
            with closing(sqlite3.connect(target.resolve().as_uri() + '?mode=ro', uri=True)) as idb:
                meta = dict(idb.execute('SELECT key, value FROM index_meta'))
            if meta.get('generation_id') != idx_rec.get('generation_id'):
                return False
        except sqlite3.Error:
            return False
    elif idx_file.is_file():
        return False
    cache = manifest.get('outputs', {}).get('school_cache')
    file = home / '.local/school_receipts_cache.json'
    return isinstance(cache, dict) and file.is_file() and store.sha256_file(file) == cache.get('sha256')


def _snapshot(ctx, *, as_of, generation_id, use_cache, apply, with_chat=False, min_amount=Decimal('50')):
    from . import reconcile_audit as RA
    if apply:
        # Rebuild the cache from authoritative receipts on every full generation;
        # a stale or corrupted cache must never seed its own replacement.
        with tempfile.TemporaryDirectory(dir=ctx['home'] / '.local') as fresh:
            state = build_state(dict(ctx, _school_cache_dir=fresh, _generation_id=generation_id), use_cache=True,
                                allow_cache_write=True, as_of=as_of)
            cache = Path(fresh) / 'school_receipts_cache.json'
            state['_school_cache'] = cache.read_bytes() if cache.exists() else b'{}'
    else:
        state = build_state(ctx, use_cache=use_cache, allow_cache_write=False, as_of=as_of)
    state['generation_id'] = generation_id if apply else state['generation_id']
    cc = CC.run(state, ctx['config'], with_chat=with_chat, min_amount=min_amount)
    audit_result = RA.run_full_audit(ctx['home'], state, ctx['config'], as_of=as_of)
    analysis = AN.compute(state, crosscheck_data=cc, audit=audit_result)
    return state, cc, audit_result, analysis


def _preview(snapshot):
    state, _, _, analysis = snapshot
    return dict(stats=state['stats'], dry_run=True, generation_id=state['generation_id'],
                report={k: len(state[k]) for k in ('claims', 'items', 'receivables')},
                personal_spend_preview=analysis['slices']['全部']['personal'])


class GenerationCheckError(FlowError):
    def __init__(self, result):
        self.result = result
        super().__init__('自检失败：' + '；'.join(result['errors']))


def _publish(ctx, snapshot, inputs):
    home = ctx['home']
    state, cc, _, analysis = snapshot
    outputs = _output_paths(home)
    with store.staging(home) as stage:
        for name, key in DERIVED.items():
            write_csv(table_path(stage, name), fields(name), state[key])
        # Stage the remaining read-only inputs at the paths expected by the checker.
        for path in [*(table_path(home, t) for t in CORE_TABLES + EXT_TABLES),
                     *(home / f for f in ('config.json', 'rules.local.json', 'taxonomy.local.json'))]:
            if path.is_file() and not (stage / path.name).exists():
                store.link_copy(path, stage / path.name)
        for src in state['sources']:
            rel = Path(src['file']) if src.get('file') else None
            if rel and not rel.is_absolute() and '..' not in rel.parts and (home / rel).is_file() and not (stage / rel).exists():
                store.link_copy(home / rel, stage / rel)
        chk = K.run(stage, state['view'], verify_sha=True)
        if not chk['ok']:
            raise GenerationCheckError(chk)
        # Preserve mtimes for identical CSVs so the DB fingerprint matches the published files.
        changed = []
        for name in DERIVED:
            rel = outputs[name]
            if (home / rel).is_file() and store.sha256_file(stage / rel) == inputs.get(str(home / rel)):
                (stage / rel).unlink()
                store.link_copy(home / rel, stage / rel)
            else:
                changed.append(rel)
        db_info = DB.rebuild(stage, state, analysis=analysis)
        db_info['path'] = str(home / outputs['ledger_db'])
        an_info = AN.write_analytics(stage, state, data=analysis)
        rep_info = R.write_all(stage, state['items'], state['claims'], state['flows'], state['links'],
                               state['extra'], as_of=state['as_of'])
        for name in REPORT_FILES:
            path = stage / '报告' / name
            if not path.stat().st_size:
                raise FlowError(f'报表为空：{name}')
            if path.suffix == '.xlsx':
                with zipfile.ZipFile(path) as book:
                    if book.testzip() or 'xl/workbook.xml' not in book.namelist():
                        raise FlowError(f'工作簿校验失败：{name}')
        for result in (an_info, rep_info):
            result['outputs'] = [str(home / Path(p).relative_to(stage)) for p in result['outputs']]
        current = _inputs(ctx, state['as_of'])
        if current != inputs:
            raise FlowError('计算期间输入已改变，请重新刷新')
        records = {}
        for name, rel in outputs.items():
            sha = store.sha256_file(stage / rel)
            records[name] = dict(path=rel, sha256=sha)
            if name in DERIVED:
                current[str(home / rel)] = sha
            elif not (home / rel).is_file() or sha != store.sha256_file(home / rel):
                changed.append(rel)
        cache_rel = '.local/school_receipts_cache.json'
        (stage / cache_rel).write_bytes(state['_school_cache'])
        cache_hash = store.sha256_file(stage / cache_rel)
        records['school_cache'] = dict(path=cache_rel, sha256=cache_hash)
        if not (home / cache_rel).exists() or store.sha256_file(home / cache_rel) != cache_hash:
            changed.append(cache_rel)
        summary = dict(stats=state['stats'], dry_run=False, report=rep_info, analytics=an_info, db=db_info,
                       crosscheck_summary=cc['summary'], check=chk, generation_id=state['generation_id'],
                       as_of=state['as_of'], cache_hit=False)
        manifest = dict(schema='flow-generation.v1', generation_id=state['generation_id'], as_of=state['as_of'],
                        built_at=store.now(), input_digest=_digest(current), outputs=records, summary=summary,
                        rule_versions=dict(schema='v3', flow_rules=state['rules']['version'],
                                           taxonomy=TX.load_taxonomy(home).get('version')))
        store.publish_generation(home, stage, manifest, changed)
        summary['receipt'] = str(receipt(home, 'refresh', summary))
        return summary


def refresh(ctx: dict, dry_run=False, take_lock=False, *, no_cache=False, use_cache=True, as_of=None):
    home = ctx['home']
    cutoff = cutoff_date(as_of)
    if not dry_run and not home.is_dir():
        raise FlowError('流水处还没建：先运行 init --apply')
    use_cache = use_cache and not no_cache
    start = perf_counter()
    with store.read_snapshot(home) if dry_run else write_lock(home, ctx['device'], take_lock):
        ctx = dict(ctx, config=load_config(home))
        manifest = store.generation(home)
        if dry_run:
            return _preview(_snapshot(ctx, as_of=cutoff, generation_id=manifest.get('generation_id', ''),
                                      use_cache=use_cache, apply=False))
        inputs = _inputs(ctx, cutoff)
        fingerprint = perf_counter()
        if use_cache and _valid_generation(home, manifest, inputs):
            return dict(manifest['summary'], cache_hit=True, timings_ms={
                'fingerprint': (fingerprint-start)*1000, 'verify': (perf_counter()-fingerprint)*1000})
        generation_id = 'gen-' + store.now()[:19].replace(':', '').replace('-', '') + '-' + uuid.uuid4().hex[:12]
        snapshot = _snapshot(ctx, as_of=cutoff, generation_id=generation_id, apply=True,
                             use_cache=use_cache and not manifest)
        calculated = perf_counter()
        result = _publish(ctx, snapshot, inputs)
        result['timings_ms'] = dict(fingerprint=(fingerprint-start)*1000, compute=(calculated-fingerprint)*1000,
                                    publish=(perf_counter()-calculated)*1000)
        return result



def status(ctx: dict, *, person='', case='', fund='', state_name='', level='claims', save='') -> dict:
    guard = write_lock(ctx['home'], ctx['device']) if save else store.read_snapshot(ctx['home'])
    with guard:
        return _status(ctx, person, case, fund, state_name, level, save)


def _fresh(ctx, cutoff=None):
    home = ctx['home']
    day = cutoff_date(cutoff)
    if not DB.is_fresh(home, day):
        return False
    manifest = store.generation(home)
    if not manifest or manifest.get('as_of') != day:
        return False
    if store._pending(home):
        # A reader holding the shared process lock sees the previous complete DB.
        return True
    return _digest(_inputs(ctx, day)) == manifest.get('input_digest')


def _status(ctx, person, case, fund, state_name, level, save):
    st = DB.chain_snapshot(ctx['home']) if _fresh(ctx) else build_state(ctx)
    rows = st['claims'] if level == 'claims' else st['items']

    def keep(r):
        if person and not PE.involved(r, person):
            return False
        if case and case not in r.get('本地案件', ''):
            return False
        if fund and fund not in (r.get('经费卡', '') + r.get('经费归属', '')):
            return False
        if state_name and state_name not in r.get('派生状态', ''):
            return False
        return True
    picked = [r for r in rows if keep(r)]
    result = {'level': level, 'filters': {'person': person, 'case': case, 'fund': fund, 'state': state_name},
              'count': len(picked), 'rows': [{k: v for k, v in r.items() if not k.startswith('_')} for r in picked]}
    if save:
        serials = {r['学校单号'] for r in picked} if level == 'claims' else set()
        claims = picked if level == 'claims' else [c for c in st['claims'] if c['学校单号'] in
                                                     {s for i in picked for s in i['_serials']}]
        items = picked if level == 'items' else [i for i in st['items'] if serials & set(i['_serials'])
                                                 or (person and PE.involved(i, person))]
        result['report'] = R.write_all(ctx['home'], items, claims, [], [], {'report_classes': []}, label=save)
    return result


@_read
def trace(ctx: dict, key: str) -> dict:
    st = DB.chain_snapshot(ctx['home'], trace_key=key) if _fresh(ctx) else build_state(ctx)
    return C.trace(st['items'], st['claims'], st['flows'], st['links'], key,
                   orders=st['orders'], order_links=st['order_links'], allocations=st['settlement_allocations'],
                   school_inflows=st['school_inflows'], settlements=st['settlements'], payments=st['view']['payments'])


def people(ctx: dict) -> dict:
    st = build_state(ctx)
    return st['people']


def link_add(ctx: dict, flow_id: str, target: str, why: str, *, role: str = '支付记录', replace: bool = False,
             apply: bool = False) -> dict:
    """人工归并一条流水到台账；写入后refresh保留。"""
    from . import resolve as RS
    if apply:
        with write_lock(ctx['home'], ctx['device']):
            view = G.load_all(ctx['profile'], ctx['config'])
            return RS.link_add(ctx['home'], ctx['device'], view, flow_id, target, why,
                               role=role, replace=replace, apply=True)
    view = G.load_all(ctx['profile'], ctx['config'])
    return RS.link_add(ctx['home'], ctx['device'], view, flow_id, target, why,
                       role=role, replace=replace, apply=False)


def link_remove(ctx: dict, link_id: str, *, why: str = '人工解除归并', apply: bool = False) -> dict:
    from . import resolve as RS
    if apply:
        with write_lock(ctx['home'], ctx['device']):
            return RS.link_remove(ctx['home'], ctx['device'], link_id, why=why, apply=True)
    return RS.link_remove(ctx['home'], ctx['device'], link_id, why=why, apply=False)


def mark(ctx: dict, flow_ids: list[str], cls: str, why: str, apply: bool = False) -> dict:
    """人工财务分类；cls为空则撤销。"""
    from . import resolve as RS
    if apply:
        with write_lock(ctx['home'], ctx['device']):
            return RS.mark(ctx['home'], ctx['device'], flow_ids, cls, why, apply=True)
    return RS.mark(ctx['home'], ctx['device'], flow_ids, cls, why, apply=False)


def categorize(ctx: dict, flow_ids: list[str], category: str, subcategory: str, why: str,
               *, tags: str = '', apply: bool = False) -> dict:
    """人工消费类目覆写；category为空则撤销。"""
    from . import resolve as RS
    if apply:
        with write_lock(ctx['home'], ctx['device']):
            return RS.categorize(ctx['home'], ctx['device'], flow_ids, category, subcategory, why,
                                 tags=tags, apply=True)
    return RS.categorize(ctx['home'], ctx['device'], flow_ids, category, subcategory, why,
                         tags=tags, apply=False)


@_read
def crosscheck(ctx: dict, *, with_chat: bool = False, min_amount: Decimal = Decimal('50')) -> dict:
    st = build_state(ctx)
    return CC.run(st, st['config'], with_chat=with_chat, min_amount=min_amount)


def analyze(ctx: dict, *, year: str = '', with_chat: bool = False, write: bool = False, as_of=None) -> dict:
    as_of = cutoff_date(as_of)
    if write:
        with write_lock(ctx['home'], ctx['device']):
            st = build_state(ctx, as_of=as_of)
            cc = CC.run(st, st['config'], with_chat=with_chat)
            home = ctx['home']
            manifest = store.generation(home)
            data = AN.compute(st, year=year, crosscheck_data=cc, as_of=as_of)
            same_generation = bool(st['generation_id']) and st['generation_id'] == manifest.get('generation_id')
            with store.staging(home) as stage:
                # A report from a different cutoff or unpublished inputs cannot replace a generation output.
                label = f'独立分析_{as_of}' if manifest and not same_generation else ''
                result = AN.write_analytics(stage, st, data=data, label=label)
                paths = [Path(path).relative_to(stage) for path in result['outputs']]
                if same_generation:
                    for rel in paths:
                        manifest['outputs'][rel.name] = dict(path=rel.as_posix(), sha256=store.sha256_file(stage / rel))
                result['outputs'] = [str(home / rel) for rel in paths]
                if same_generation:
                    manifest['summary']['analytics'] = result
                store.commit_staged(home, stage, [rel.as_posix() for rel in paths],
                                    manifest=manifest if same_generation else None)
                return result
    with store.read_snapshot(ctx['home']):
        return _analyze(ctx, year, with_chat, as_of)


def _analyze(ctx, year, with_chat, as_of):
    data = None
    if not with_chat and _fresh(ctx, as_of):
        with DB.reader(ctx['home']) as con:
            cached = con.execute("SELECT value FROM metadata WHERE key='analysis'").fetchone()
        if cached:
            data = json.loads(cached[0])
            data['as_of'] = as_of
            data['generation_id'] = store.generation(ctx['home'])['generation_id']
        if data:
            data['active_year'] = year if year in data['slices'] else '全部'
    if data is None:
        st = build_state(ctx, as_of=as_of)
        cc_data = CC.run(st, st['config'], with_chat=True) if with_chat else None
        data = AN.compute(st, year=year, crosscheck_data=cc_data)
    s = data['slices'][data['active_year']]
    return {
        'as_of': data['as_of'], 'generation_id': data['generation_id'],
        'active_year': data['active_year'], 'years': data['years'],
        'personal': s['personal'], 'pending_outflow': s['pending_outflow'],
        'cashflow_buckets': {k:tuple(v) for k,v in s['cashflow_buckets'].items()}, 'categories': s['categories'],
        'months': s['months'], 'top_merchants': s['top_merchants'][:15],
        'channels': s['channels'], 'top_uncategorized': s['top_uncategorized'][:10],
        'receivables': data['reimbursement']['receivables'],
    }


@_read
def query_view(ctx: dict, view_name: str, *, month: str = '', category: str = '', person: str = '',
               limit: int = 200) -> dict:
    return DB.query_view(ctx['home'], view_name, month=month, category=category, person=person, limit=limit)


@_read
def search(ctx, **filters):
    return DB.search_flows(ctx['home'], **filters)


@_read
def insights(ctx, year='', *, as_of=None):
    cutoff = cutoff_date(as_of)
    if _fresh(ctx, cutoff):
        from .insights import indexed_insights

        return indexed_insights(ctx['home'], year, as_of=cutoff)
    return AN.compute_insights(build_state(ctx, as_of=cutoff), ctx['home'], year, as_of=cutoff)


def budget(ctx, *, init_sample=False, apply=False):
    from .insights import SAMPLE

    path = ctx['home'] / 'budgets.local.json'
    if init_sample:
        if apply:
            with write_lock(ctx['home'], ctx['device']):
                if path.exists():
                    raise FlowError('预算配置已存在')
                write_json(path, SAMPLE)
        return {'path': str(path), 'sample': SAMPLE, 'applied': apply}
    return insights(ctx)['budgets']


def settle_add(ctx, serial_no, payee, received_amount, why, *, flow_id='', deduction_amount='', **options):
    from . import resolve

    with write_lock(ctx['home'], ctx['device']) if options.get('apply') else nullcontext():
        school, _ = S.build(ctx['profile'])
        return resolve.settle_add(
            ctx['home'],
            ctx['device'],
            {'school_rows': school, 'cases': G.read_cases(ctx['profile'])},
            serial_no,
            payee,
            received_amount,
            why,
            flow_id=flow_id, deduction_amount=deduction_amount, **options,
        )


def settle_remove(ctx, settlement_id, **options):
    from . import resolve

    with write_lock(ctx['home'], ctx['device']) if options.get('apply') else nullcontext():
        return resolve.settle_remove(ctx['home'], ctx['device'], settlement_id, **options)


def export_beancount(ctx, **options):
    from . import export

    with write_lock(ctx['home'], ctx['device']):
        return export.export_beancount(ctx['home'], build_state(ctx), profile=ctx['profile'], config=ctx['config'], **options)


def export_csv(ctx, view, out, **filters):
    from . import export

    with write_lock(ctx['home'], ctx['device']):
        return export.export_view_csv(ctx['home'], view, out, profile=ctx['profile'], config=ctx['config'], **filters)


def export_view_csv(ctx, view_name, out_path, **filters):
    return export_csv(ctx, view_name, out_path, **filters)


def build_index(ctx: dict, *, scan_evidence: bool = True, incremental: bool = True) -> dict:
    """构建或增量刷新多维统一倒排索引与凭证文件图索引（.local/search_index.db）。"""
    from . import indexer as IX

    return IX.build_index(ctx['home'], ctx['profile'], ctx['config'],
                          scan_evidence=scan_evidence, incremental=incremental)


@_read
def omni_search(ctx: dict, query: str = '', *, entity_types: tuple[str, ...] = (), date_from: str = '',
                date_to: str = '', min_amount: Decimal | None = None, max_amount: Decimal | None = None,
                limit: int = 50) -> dict:
    from . import indexer as IX

    return IX.omni_search(ctx['home'], query, entity_types=entity_types, date_from=date_from,
                          date_to=date_to, min_amount=min_amount, max_amount=max_amount, limit=limit)


@_read
def find_by_ref(ctx: dict, ref_key: str, *, max_depth: int = 2) -> dict:
    from . import indexer as IX

    return IX.find_by_ref(ctx['home'], ref_key, max_depth=max_depth)


@_read
def audit_evidence_gaps(ctx: dict, *, limit: int = 100) -> dict:
    from . import indexer as IX

    return IX.audit_evidence_gaps(ctx['home'], limit=limit)


def scan_dropzone(ctx: dict, drop_dir: str) -> dict:
    from . import connectors as CN

    return CN.scan_dropzone(ctx['home'], Path(drop_dir))


def sniff_table(ctx: dict, file: str) -> dict:
    from . import connectors as CN

    return CN.sniff_unknown_table(Path(file))


@_read
def fetch_plan(ctx: dict, *, as_of: str = '') -> dict:
    from . import connectors as CN

    home = ctx['home']
    flows = read_csv(table_path(home, 'flow_records'), fields('flow_records'))
    sources = read_csv(table_path(home, 'flow_sources'), fields('flow_sources'))
    return CN.build_fetch_plan(home, ctx['config'], flows, sources, as_of=as_of)


def suggest_rules(ctx: dict, *, min_count: int = 2, min_total: Decimal = Decimal('50'),
                  max_proposals: int = 30, apply: bool = False) -> dict:
    with write_lock(ctx['home'], ctx['device']) if apply else store.read_snapshot(ctx['home']):
        return _suggest_rules(ctx, min_count, min_total, max_proposals, apply)


def _suggest_rules(ctx, min_count, min_total, max_proposals, apply):
    from . import rule_learner as RL
    home = ctx['home']
    flows = read_csv(table_path(home, 'flow_records'), fields('flow_records'))
    taxonomy = TX.load_taxonomy(home)
    out = RL.propose_taxonomy_rules(flows, taxonomy, min_count=min_count, min_total=min_total,
                                    max_proposals=max_proposals)
    if apply:
        out['apply_result'] = RL.apply_proposals(home, out['proposals'], device=ctx['device'], apply=True)
    else:
        out['apply_result'] = RL.apply_proposals(home, out['proposals'], device=ctx['device'], apply=False)
    return out


@_read
def reconcile_audit(ctx: dict, *, as_of: str = '') -> dict:
    from . import reconcile_audit as RA

    state = build_state(ctx, as_of=as_of)
    return RA.run_full_audit(ctx['home'], state, state['config'], as_of=state['as_of'])


def monthly_digest(ctx, *, month='', write=False, as_of=None):
    from . import digest as DG
    with write_lock(ctx['home'], ctx['device']) if write else store.read_snapshot(ctx['home']):
        state = build_state(ctx, as_of=as_of)
        fn = DG.write_monthly_digest if write else DG.build_monthly_digest
        return fn(ctx['home'], state, state['config'], month=month, as_of=state['as_of'])


@_read
def coverage_report(ctx, *, as_of=None):
    home = ctx['home']
    return compute_coverage(*(read_csv(table_path(home, t), fields(t))
                              for t in ('accounts', 'flow_sources', 'flow_records')), as_of=cutoff_date(as_of))


def fetch_cycle_update(ctx, month, account_id, channel, stage, **options):
    from .connectors import update_fetch_cycle
    return update_fetch_cycle(ctx['home'], month, account_id, channel, stage, device=ctx['device'], **options)


def school_inflows_report(ctx):
    return build_state(ctx)['school_inflow_report']


@_read
def reclassify_preview(ctx):
    home = ctx['home']
    rules = json.loads((store.REPO / 'data/flow_rules.json').read_bytes())
    local = home / 'rules.local.json'
    return CL.preview_reclassify(read_csv(table_path(home, 'flow_records'), fields('flow_records')), rules,
                                 json.loads(local.read_bytes()) if local.exists() else {},
                                 read_csv(table_path(home, 'decisions')), links=read_csv(table_path(home, 'flow_links')),
                                 view=G.load_all(ctx['profile'], ctx['config']), config=ctx['config'])


@_read
def ai_reconcile_preview(ctx, *, as_of=None):
    from .activity_migration import build_ai_reconcile_proposals
    return build_ai_reconcile_proposals(build_state(ctx, as_of=as_of), as_of=cutoff_date(as_of))


def activity_migrate(ctx, batch_spec_path, target_dir, *, init_only=False, apply=False):
    from .activity_migration import init_activity_ledger, migrate_batch
    target = Path(target_dir).resolve()
    if init_only:
        return init_activity_ledger(target, apply=apply)
    spec = json.loads(Path(batch_spec_path).read_bytes())
    spec['other_homes'] = {name: str(p) for name, p in G.ledger_homes(ctx['profile']) if p.resolve() != target}
    return migrate_batch(spec, target, apply=apply)


def apply_proposals(ctx, proposals, *, apply=False):
    from . import rule_learner
    return rule_learner.apply_proposals(ctx['home'], proposals, device=ctx['device'], apply=apply)


def pipeline(ctx: dict, *, batch: str = '', since: str = '', with_chat: bool = False,
             with_index: bool = False, min_amount: Decimal = Decimal('50'), apply: bool = False,
             take_lock: bool = False, as_of=None) -> dict:
    from . import pipeline as PL
    return PL.run(ctx, batch=batch, since=since, with_chat=with_chat, with_index=with_index,
                  min_amount=min_amount, apply=apply, take_lock=take_lock, as_of=as_of)


@_read
def check(ctx: dict, *, verify_sha: bool = False) -> dict:
    view = G.load_all(ctx['profile'], ctx['config'])
    return K.run(ctx['home'], view, verify_sha=verify_sha)


audit = reconcile_audit
digest = monthly_digest


README = """# 记账（流水处）

整体个人消费与报销管理体系的私有数据：各渠道付款流水、平台订单明细、账户清单、归并决策、到账与个人消费分析。
不进Git，只在本人设备间同步；卡号、账号只存末四位，密码、验证码和原始私聊正文不进来。

- 设计与裁决：报销工具仓`docs/整体报销记账体系_20261201.md`、`DECISIONS.md` D0018。
- 命令：在工具仓根目录运行`python3 tools/flow_ledger <命令>`，`--help`看全部。
- 报告：`报告/报销单总表.xlsx`、`报告/费用明细总表.xlsx`、`报告/应收与成员往来.xlsx`、`报告/待处理与汇总.md`、`报告/个人消费分析.md`、`报告/个人消费分析.xlsx`、`报告/个人财务与报销看板.html`。
- 本地派生SQLite查询索引：`.local/ledger.db`（每次`refresh`原子重建，用`query <视图名>`只读查询）。
- 这里的表除`accounts.csv`、`config.json`、`rules.local.json`、`taxonomy.local.json`、`parsers/`外都由工具生成，不手改。
"""
