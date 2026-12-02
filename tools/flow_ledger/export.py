"""只读业务数据，生成独立的交换文件。"""

from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import os
import re
from datetime import date
from pathlib import Path

from . import db
from .link import _wallet_bank_direction
from .ledgers import ledger_homes
from .schema import TABLES
from .store import REPO, FlowError, load_config, load_profile, money, write_csv, write_text


def _destination(home, path, profile, config, homes=()):
    home = Path(home).resolve()
    requested = Path(path).expanduser().absolute()
    dest = requested.resolve()
    if profile is None and (os.environ.get('FLOW_LEDGER_PROFILE') or os.environ.get('AI_LEDGER_PROFILE')
                            or (REPO / '.local' / 'ai-ledger-profile.json').is_file()):
        profile = load_profile()
    roots = [home / name for name in ('原件', '收件', '回执', '.local', 'parsers')]
    roots.extend(home / filename for filename, _ in TABLES.values())
    roots.extend(Path(h['path']) for h in homes if h.get('path'))
    for source in (load_config(home), config or {}, profile or {}):
        roots.extend(Path(source[k]) for k in ('lab_home', 'activity_home', 'fts_home') if source.get(k))
    if profile and profile.get('profile_path'):
        # Older profile loaders discard fts_home when normalizing the profile.
        stored = json.loads(Path(profile['profile_path']).read_text(encoding='utf-8'))
        if stored.get('fts_home'):
            roots.append(Path(stored['fts_home']))
    if profile and profile.get('lab_home') and profile.get('activity_home'):
        paths = dict(profile)
        for key in ('lab_home', 'activity_home', 'projects_root'):
            if paths.get(key):
                paths[key] = Path(paths[key])
        paths['aliases'] = {k: Path(v) for k, v in (paths.get('aliases') or {}).items()}
        roots.extend(path for _, path in ledger_homes(paths))
    ancestors = [p for p in (dest, *dest.parents) if p.exists()]
    ancestor_ids = {(st.st_dev, st.st_ino) for st in (p.stat() for p in ancestors)}
    def inside(root):
        if dest.is_relative_to(root.resolve()):
            return True
        if root.exists():
            st = root.stat()
            return (st.st_dev, st.st_ino) in ancestor_ids
        return False
    if any(inside(root) or requested.is_relative_to(root.absolute()) for root in roots):
        raise FlowError('导出目标位于受保护的账本或原件目录')
    if (dest.suffix.lower() == '.csv' and inside(home) and not inside(home / '报告')
            and (dest.parent == home or dest.exists())):
        raise FlowError('拒绝覆盖流水处正本 CSV')
    if dest.suffix.lower() in ('.db', '.json'):
        raise FlowError('导出路径与账本数据冲突')
    return dest


def _safe(text):
    # 账单附言可能带空格分隔的完整卡号，导出只取脱敏后的商户名。
    return re.sub(r'\d(?:[ -]*\d){4,}', lambda m: '尾号' + re.sub(r'\D', '', m[0])[-4:], text)


def _component(value):
    # 中文类目直接保留，英文前缀保证科目分段符合Beancount语法。
    return 'C' + (re.sub(r'[^\w-]', '-', _safe(value), flags=re.UNICODE).replace('_', '-') or 'Unknown')


def export_beancount(home, state, *, out_path=None, year='', profile=None, config=None):
    dest = _destination(home, out_path or home / '报告' / 'ledger.beancount', profile or state.get('profile'),
                        config or state.get('config'), state.get('view', {}).get('homes', []))
    flows = state['flows']
    by_id = {f['flow_id']: f for f in flows}
    accounts = {a['account_id']: a for a in state.get('accounts', [])}
    opened, txs, skipped = defaultdict(set), [], 0
    for f in flows:
        at = (f.get('occurred_at') or '')[:10]
        if f.get('dup_of') or not at.startswith(year):
            continue
        direction = '收入' if f.get('refund_of') else f.get('direction')
        if direction not in ('收入', '支出'):
            direction = _wallet_bank_direction(f)
        if direction not in ('收入', '支出'):
            skipped += 1
            continue
        try:
            date.fromisoformat(at)
        except ValueError as exc:
            raise FlowError('流水日期无效，无法导出') from exc
        amount = money(f.get('amount'))
        currency = f.get('currency') or 'CNY'
        currency = 'CNY' if currency == '人民币' else currency.upper()
        if not re.fullmatch('[A-Z]{3}', currency) or amount is None:
            raise FlowError('流水金额或币种无效')
        key = f.get('account_id') or f.get('channel') or 'Unknown'
        a = accounts.get(key, {})
        kind = a.get('kind', '')
        root = (
            'Liabilities:Credit'
            if kind in ('信用卡', '消费信贷', '信用支付', '信用账户')
            else (
                'Assets:Wallet'
                if '钱包' in kind or '余额' in kind or (not a and f.get('channel') in ('微信支付', '支付宝'))
                else 'Assets:Bank'
            )
        )
        tail = re.sub(r'\D', '', a.get('tail4', ''))[-4:]
        account = root + ':A' + hashlib.sha256(key.encode()).hexdigest()[:8] + ('-' + tail if tail else '')
        orig = by_id.get(f.get('refund_of'), f)
        if orig is not f and (orig.get('currency') or 'CNY').replace('人民币', 'CNY').upper() != currency:
            raise FlowError('退款币种与原交易不一致')
        cls = orig.get('classification')
        if cls in ('已登记报销', '报销到账'):
            other = 'Assets:Receivables:Reimbursement'
        elif cls == '投资理财':
            other = 'Assets:Investments'
        elif cls in ('内部转账', '还款', '成员结清'):
            other = 'Assets:Transfers'
        elif direction == '收入' and orig is f and cls != '退款':
            other = {'奖助学金': 'Income:School:Scholarship', '劳务稿酬': 'Income:School:Labor'}.get(
                cls, 'Income:Other'
            )
        else:
            other = 'Expenses:' + _component(orig.get('spend_category') or 'Unknown')
        signed = amount.quantize(money('0.01')) * (1 if direction == '收入' else -1)
        name = json.dumps(_safe(f.get('merchant_norm') or f.get('counterparty') or '流水'), ensure_ascii=False)
        txs.append(
            (at, f['flow_id'], f'{at} * {name}\n  {account}  {signed:.2f} {currency}\n  {other}  {-signed:.2f} {currency}')
        )
        opened[account].add(currency)
        opened[other].add(currency)
    txs.sort()
    first = txs[0][0] if txs else ''
    lines = [f"{first} open {account} {','.join(sorted(opened[account]))}"  for account in sorted(opened)]
    write_text(dest, '\n'.join(lines) + '\n\n' + '\n\n'.join(t[2] for t in txs) + '\n')
    return {'path': str(dest), 'transactions': len(txs), 'skipped_non_cash': skipped}


def export_view_csv(home, view_name, out_path, *, profile=None, config=None, **filters):
    dest = _destination(home, out_path, profile, config)
    result = db.query_view(home, view_name, **{'limit': None, **filters})
    with db.reader(home) as con:
        columns = [r[1] for r in con.execute(f'PRAGMA table_info("{view_name}")')]
    # Dates and monetary strings must round trip. Redact identifiers and free text in every view.
    def public_cell(key, value):
        if not isinstance(value, str):
            return value
        if key in {'occurred_at', 'month', 'year', 'earliest_month', 'latest_month'} or key.endswith('_date'):
            return value
        if money(value) is not None and (key.endswith(('_amount', '_diff', '_net', '_cents')) or
                                         key in {'amount', 'received'}):
            return value
        return _safe(value)
    rows = [{key: public_cell(key, value) for key, value in row.items()} for row in result['rows']]
    write_csv(dest, columns, rows)
    return {'path': str(dest), 'count': result['count'], 'view': view_name}
