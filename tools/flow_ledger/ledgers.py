"""现有正本的只读适配：lab、FTS、活动处台账，各案件，学校单据回执。

这里只读不写。要接新的一类正本，在LEDGER_READERS加一个函数，返回同样形状的记录。
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
from itertools import chain
from pathlib import Path

from .store import write_text, money, norm_ref, person_name, read_csv, resolve_ref

LAB_TABLES = ('payments', 'invoices', 'invoice_payments', 'draft_expenses', 'claims', 'claim_items', 'people',
              'funds', 'ai_expenses', 'ai_recharges')


def ledger_homes(profile: dict) -> list[tuple[str, Path]]:
    """lab、activity，以及fund_homes.json的id_ledgers（如FTS）。"""
    homes = [('lab', profile['lab_home']), ('activity', profile['activity_home'])]
    fund_homes = profile['activity_home'] / 'fund_homes.json'
    if fund_homes.is_file():
        data = json.loads(fund_homes.read_text(encoding='utf-8'))
        for name, ref in (data.get('id_ledgers') or {}).items():
            homes.append((name, resolve_ref(profile, ref)))
    seen, result = set(), []
    for name, path in homes:
        key = str(path.resolve()) if path.exists() else str(path)
        if key not in seen and path.is_dir():
            seen.add(key)
            result.append((name, path))
    return result


def _ai_claims(text: str) -> dict:
    try:
        data = json.loads(text) if text else {}
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def read_ledger_home(home: str, path: Path, config: dict) -> dict:
    data = {name: read_csv(path / f'{name}.csv') for name in LAB_TABLES}
    for row in data['funds'] + data['people']:
        row['_home'] = home
    for row in data['payments']:
        row['_home'] = home
        row['_amount'] = money(row.get('amount'))
        row['_payer'] = person_name(row.get('payer', ''), config)
        row['_ref'] = norm_ref(row.get('transaction_ref', ''))
    for name in ('invoices', 'invoice_payments', 'draft_expenses', 'claims', 'claim_items'):
        for row in data[name]:
            row['_home'] = home
            row['_amount'] = money(row.get('amount'))
    for row in data['ai_recharges']:
        row['_home'] = home
        row['_amount'] = money(row.get('paid')) if money(row.get('paid')) is not None else money(row.get('face'))
        row['_id'] = f'R{row.get("seq", "")}'
    for row in data['ai_expenses']:
        row['_home'] = home
        row['_claims'] = _ai_claims(row.get('finance_claims', ''))
        row['_payer'] = person_name(row.get('payer', ''), config)
        row['_amount'] = money(row.get('paid')) if money(row.get('paid')) is not None else money(row.get('estimate'))
    return data


def read_cases(profile: dict) -> list[dict]:
    """各案件：当前学校单号、撤销过的单号、申报额、经费、按人收款分配、办理账号（cases/<case_id>/）。
    电话、身份证等不取。"""
    cases = []
    root = profile['reimbursement_root'] / 'cases'
    for case_dir in sorted(p for p in root.glob('*') if p.is_dir()):
        merged: dict = {}
        cancelled: set[str] = set()
        form_file = case_dir / 'form.json'
        form = {}
        if form_file.is_file():
            try:
                form = json.loads(form_file.read_text(encoding='utf-8'))
            except (json.JSONDecodeError, UnicodeDecodeError):
                form = {}
        if isinstance(form, dict) and form.get('serial'):
            merged['serial'] = str(form['serial'])
        for name in ('case.json', 'state.json'):
            file = case_dir / name
            if not file.is_file():
                continue
            try:
                doc = json.loads(file.read_text(encoding='utf-8'))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(doc, dict):
                if doc.get('serial'):
                    merged['serial'] = str(doc['serial'])
                for key in ('title', 'name', 'summary'):
                    if doc.get(key) and not merged.get('title'):
                        merged['title'] = str(doc[key])
                cancelled.update(_find_values(doc, ('cancelled_serial',)))
        if merged.get('serial') or cancelled or form:
            form = form if isinstance(form, dict) else {}
            payees = [{'name': p.get('name', ''), 'person_id': p.get('person_id', ''), 'mode': p.get('mode', ''),
                       'amount': money(p.get('amount'))}
                      for p in form.get('payments') or [] if isinstance(p, dict)]
            fields = ((form.get('basic') or {}).get('fields') or {}) if isinstance(form.get('basic'), dict) else {}
            cases.append({'case_id': case_dir.name, 'serial': merged.get('serial', ''),
                          'cancelled_serials': sorted(cancelled - {merged.get('serial', '')}),
                          'title': merged.get('title', '') or fields.get('t-abst', ''),
                          'amount': money(form.get('amount')), 'account': form.get('expected_userid', ''),
                          'funding': [f.get('code', '') for f in form.get('funding') or [] if isinstance(f, dict)],
                          'payees': payees,
                          'workflow_status': ((form.get('review') or {}).get('workflow_status', '')
                                              if isinstance(form.get('review'), dict) else '')})
    return cases


def _find_values(obj, keys: tuple[str, ...]) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and isinstance(v, (str, int)) and str(v):
                found.add(str(v))
            found |= _find_values(v, keys)
    elif isinstance(obj, list):
        for item in obj:
            found |= _find_values(item, keys)
    return found


def read_school_receipts(profile=None, extra_dirs=(), *, cases_root=None, cache_path=None, cache_dir=None,
                         use_cache=True, allow_cache_write: bool = False) -> list[dict]:
    """Read saved bills-list receipts from a profile or an explicit receipt tree."""
    if cases_root is not None:
        if profile is not None:
            raise ValueError('supply either profile or cases_root')
        profile = cases_root
    if not isinstance(profile, dict):
        root = Path(profile)
        extra_dirs = (root, *extra_dirs)
        profile = {}
    return _receipt_scan(profile, extra_dirs, cache_dir, use_cache, columns=None,
                         cache_path=cache_path, allow_cache_write=allow_cache_write)


def _job_files(root):
    # 直接stat输出文件，避免glob对同一个末级路径做两次元数据查询。
    if root.is_dir():
        with os.scandir(root) as groups:
            for group in groups:
                if not group.name.startswith('.') and group.is_dir():
                    with os.scandir(group.path) as jobs:
                        for job in jobs:
                            if not job.name.startswith('.') and job.is_dir():
                                yield os.path.join(job.path, 'output.json')


def _receipt_scan(profile, extra_dirs, cache_dir, use_cache, columns, *, cache_path=None, allow_cache_write=False):
    paths = chain(
        _job_files(profile['reimbursement_root'] / '.local' / 'assistant_jobs') if profile.get('reimbursement_root') else (),
        *(glob.iglob(str(Path(d) / '**' / '*.json'), recursive=True) for d in extra_dirs),
    )
    cache = None
    old = {}
    if cache_path is not None or cache_dir is not None or profile.get('flow_home'):
        if cache_path is not None:
            cache = Path(cache_path)
        else:
            folder = Path(cache_dir) if cache_dir is not None else Path(profile['flow_home']) / '.local'
            cache = folder / 'school_receipts_cache.json'
    if use_cache and cache:
        try:
            old = json.loads(cache.read_bytes())
        except (OSError, ValueError):
            pass
        if not isinstance(old, dict):
            old = {}
    entries, receipts = {}, []
    for file in paths:
        if file == str(cache):
            continue
        try:
            with open(file, 'rb') as handle:
                st = os.fstat(handle.fileno())
                raw = handle.read()
            digest = hashlib.sha256(raw).hexdigest()
            stamp = [st.st_mtime_ns, st.st_size]
            entry = old.get(file)
            if (
                not isinstance(entry, dict)
                or entry.get('sha256') != digest
                or entry.get('stamp') != stamp
                or entry.get('is_bills_list') not in (True, False)
                or (entry.get('is_bills_list') and (
                    entry.get('projected') != bool(columns) or not isinstance(entry.get('receipt'), dict)
                    or not isinstance(entry['receipt'].get('rows'), list) or 'observed_at' not in entry['receipt']
                ))
            ):
                result = None
                if b'"bills-list"' in raw:
                    try:
                        doc = json.loads(raw)
                        result = doc.get('result') if isinstance(doc, dict) else None
                    except ValueError:
                        pass
                ok = isinstance(result, dict) and result.get('action') == 'bills-list' and result.get('ok')
                entry = {'sha256': digest, 'stamp': stamp, 'is_bills_list': bool(ok)}
                if ok:
                    rows = result.get('rows') or []
                    if columns is not None:
                        rows = [{k: r[k] for k in columns if k in r} for r in rows]
                    entry['projected'] = bool(columns)
                    entry['receipt'] = {
                        'file': file,
                        'observed_at': result.get('observed_at', ''),
                        'account': result.get('expected_userid', ''),
                        'complete': bool(result.get('complete')),
                        'rows': rows,
                    }
            entries[file] = entry
            if entry.get('is_bills_list'):
                receipts.append(entry['receipt'])
        except OSError:
            continue
    if use_cache and allow_cache_write and cache and entries != old:
        write_text(cache, json.dumps(entries, ensure_ascii=False, separators=(',', ':')))
    receipts.sort(key=lambda r: r['observed_at'])
    return receipts


def load_all(profile: dict, config: dict) -> dict:
    """把所有正本读成一个只读视图，供归并、全链总表和追溯共用。"""
    view = {'homes': [], 'payments': [], 'invoices': [], 'invoice_payments': [], 'draft_expenses': [],
            'claims': [], 'claim_items': [], 'ai_expenses': [], 'ai_recharges': [], 'people': [], 'funds': [],
            'cases': []}
    for reader in LEDGER_READERS:
        part = reader(profile, config)
        for key, rows in part.items():
            view.setdefault(key, []).extend(rows)
    return view


def _read_homes(profile: dict, config: dict) -> dict:
    part: dict = {'homes': []}
    for home, path in ledger_homes(profile):
        data = read_ledger_home(home, path, config)
        part['homes'].append({'home': home, 'path': str(path)})
        for key, rows in data.items():
            part.setdefault(key, []).extend(rows)
    return part


def _read_cases(profile: dict, config: dict) -> dict:
    return {'cases': read_cases(profile)}


LEDGER_READERS = [_read_homes, _read_cases]


def read_all(profile: dict, config: dict, *, allow_cache_write: bool = False, use_cache=True) -> dict:
    view = load_all(profile, config)
    view['school_receipts'] = read_school_receipts(profile, use_cache=use_cache, allow_cache_write=allow_cache_write)
    return view
