"""学校单据快照：从财务工具保存的`bills-list`只读回执取每张单的最新状态，并对上本地案件。

只取单号、类型、日期、经费卡、摘要、状态、审批与凭证日期、金额、收款人；电话等字段不进流水处。
"""
from __future__ import annotations

import re
from pathlib import Path

from .ledgers import read_cases, _receipt_scan
from .store import fmt_money, money


SNAPSHOT_COLUMNS = (
    't.abst',
    't.banksname',
    't.bx_typename',
    't.lc_finish',
    't.pz_amt',
    't.pz_date',
    't.pz_uni_no',
    't.real_info',
    't.req_date',
    't.serial_no',
    't.sp_findate',
    't.status',
    't.status_name',
    't.total_amt',
    't.uni_prj_code',
)


def read_snapshot_receipts(profile, extra_dirs=(), *, cache_dir=None, use_cache=True, allow_cache_write=False):
    return _receipt_scan(profile, extra_dirs, cache_dir, use_cache, columns=SNAPSHOT_COLUMNS,
                         allow_cache_write=allow_cache_write)


def _payees(text: str) -> str:
    names = [re.sub(r'<[^>]+>', '', n).strip() for n in re.split(r'<br\s*/?>|[,，;；]', text or '')]
    return '；'.join(n for n in names if n)


def build(profile: dict, extra_dirs: list[Path] = (), *, cache_dir=None, use_cache=True, cases=None, allow_cache_write=False) -> tuple[list[dict], dict]:
    receipts = read_snapshot_receipts(profile, extra_dirs, cache_dir=cache_dir, use_cache=use_cache, allow_cache_write=allow_cache_write)
    if cases is None:
        cases = read_cases(profile)
    by_serial: dict[str, list[str]] = {}
    for case in cases:
        if case['serial']:
            by_serial.setdefault(case['serial'], []).append(case['case_id'])
    snapshots = []
    for rec in receipts:
        root = str(profile['reimbursement_root'])
        source = rec['file'][len(root) + 1:] if rec['file'].startswith(root) else rec['file']
        for row in rec['rows']:
            serial = str(row.get('t.serial_no') or '').strip()
            if not serial:
                continue
            snapshots.append({
                'serial_no': serial, 'account': rec['account'], 'bill_type': row.get('t.bx_typename', ''),
                'req_date': row.get('t.req_date', ''), 'fund_code': row.get('t.uni_prj_code', ''),
                'abstract': row.get('t.abst', ''), 'status_code': str(row.get('t.status', '')),
                'status_name': row.get('t.status_name', ''), 'finished': row.get('t.lc_finish', ''),
                'approved_at': row.get('t.sp_findate', ''), 'voucher_no': row.get('t.pz_uni_no', ''),
                'voucher_date': row.get('t.pz_date', ''), 'voucher_amount': fmt_money(money(row.get('t.pz_amt'))),
                'total_amount': fmt_money(money(row.get('t.total_amt'))), 'payees': _payees(row.get('t.banksname', '')),
                'applicant': re.sub(r'^[A-Z]{2}\d+-', '', row.get('t.real_info', '') or ''),
                'case_ids': '；'.join(by_serial.get(serial, [])), 'observed_at': rec['observed_at'], 'source': source})
    rows = sorted(merge_observations(snapshots), key=lambda r: (r['req_date'], r['serial_no']))
    stats = {'receipts': len(receipts), 'claims': len(rows), 'cases_with_serial': len(by_serial),
             'latest_observed_at': receipts[-1]['observed_at'] if receipts else ''}
    return rows, stats


def merge_observations(rows):
    # New status, payee and voucher fields are a single observation. Never restore
    # stale payment evidence when a newer observation clears those fields.
    latest = {}
    for row in sorted(rows, key=lambda r: (r.get('observed_at', ''), sum(bool(v) for v in r.values()),
                                            r.get('source', ''), r.get('account', ''))):
        serial = row['serial_no']
        old = latest.get(serial, {})
        merged = dict(row)
        for field in ('bill_type', 'req_date', 'abstract', 'fund_code', 'applicant', 'case_ids'):
            if not merged.get(field) and old.get(field):
                merged[field] = old[field]
        latest[serial] = merged
    return [latest[k] for k in sorted(latest)]


def state_of(claim: dict, rules: dict) -> tuple[str, bool]:
    """学校状态 → 派生状态（规则表school_status，按顺序第一条命中）。返回（状态，是否要处理）。"""
    for rule in rules.get('school_status', []):
        if rule.get('name_contains') and rule['name_contains'] not in claim.get('status_name', ''):
            continue
        if rule.get('lc_finish') and rule['lc_finish'] != claim.get('finished', ''):
            continue
        if rule.get('code') and rule['code'] != claim.get('status_code', ''):
            continue
        return rule['state'], bool(rule.get('issue'))
    return '审批中', False
