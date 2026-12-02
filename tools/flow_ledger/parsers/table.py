"""按JSON配置解析表格账单（CSV、XLSX）。

配置字段：
  name、version、channel、kind（如“账单导出”）、encodings、
  detect.any_line_contains：开头文字里出现任一即认作本格式；
  header.required：表头必须有的字段（用columns里的逻辑名）；
  columns：逻辑名 → 可能的表头写法（按顺序取第一个出现的）；
    逻辑名：occurred_at、kind_text、counterparty、counterparty_account、description、direction、amount、
    debit、credit（银行借贷两列时用）、currency、funding_text、status、txn_ref、merchant_order_ref、
    platform_order_ref、bank_ref、balance_after、note；
  direction_map：表内收支写法 → 支出/收入/不计收支；没有收支列时按debit/credit或金额正负判断；
  skip_status：状态含这些字样的行不导入，只计数（交易关闭、待付款等）；
  kind_rules：[{field, contains, kind}]，按顺序取第一条命中，缺省为“消费”；
  period_regex：开头文字里取账单起止日期；funding_default：没有付款方式列时的缺省；
  time_basis、timezone。
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree

from ..store import FlowError, mask_digits, money, norm_ref, parse_time, iso, tail4
from . import Parser

LOGICAL = ('occurred_at', 'kind_text', 'counterparty', 'counterparty_account', 'description', 'direction', 'amount',
           'debit', 'credit', 'currency', 'funding_text', 'status', 'txn_ref', 'merchant_order_ref',
           'platform_order_ref', 'bank_ref', 'balance_after', 'note')


def parser_from_profile(profile: dict, origin: str) -> Parser:
    for key in ('name', 'version', 'channel', 'columns'):
        if not profile.get(key):
            raise FlowError(f'{origin}: 缺少{key}')
    unknown = set(profile['columns']) - set(LOGICAL)
    if unknown:
        raise FlowError(f'{origin}: 未知列名{sorted(unknown)}')
    markers = (profile.get('detect') or {}).get('any_line_contains') or []
    suffixes = {'.' + s.lower().lstrip('.') for s in profile.get('formats', ['csv', 'xlsx'])}

    def detect(path: Path, text: str) -> bool:
        return path.suffix.lower() in suffixes and any(m in text for m in markers)

    return Parser(name=profile['name'], version=str(profile['version']), channel=profile['channel'],
                  kind=profile.get('kind', '账单导出'), detect=detect,
                  parse=lambda path: parse_table(path, profile), origin=origin, profile=profile)


# ---------- 读文件 ----------

def read_rows(path: Path, profile: dict) -> list[list[str]]:
    if path.suffix.lower() in {'.xlsx', '.xlsm'}:
        return read_xlsx_rows(path)
    raw = path.read_bytes()
    for encoding in profile.get('encodings') or ['utf-8-sig', 'gb18030']:
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise FlowError(f'{path.name}：按{profile.get("encodings")}都解不开编码')
    return [[cell.strip() for cell in row] for row in csv.reader(io.StringIO(text))]


def read_xlsx_rows(path: Path) -> list[list[str]]:
    """只用标准库读XLSX第一张表（共享字符串和内联字符串），不依赖openpyxl。"""
    ns = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    with zipfile.ZipFile(path) as zf:
        shared = []
        if 'xl/sharedStrings.xml' in zf.namelist():
            root = ElementTree.fromstring(zf.read('xl/sharedStrings.xml'))
            for si in root.findall('m:si', ns):
                shared.append(''.join(t.text or '' for t in si.iter(f'{{{ns["m"]}}}t')))
        sheets = sorted(n for n in zf.namelist() if re.fullmatch(r'xl/worksheets/sheet\d+\.xml', n))
        if not sheets:
            raise FlowError(f'{path.name}：没有工作表')
        root = ElementTree.fromstring(zf.read(sheets[0]))
    rows = []
    for row in root.iter(f'{{{ns["m"]}}}row'):
        cells: dict[int, str] = {}
        for cell in row.findall('m:c', ns):
            ref = cell.get('r', '')
            col = _col_index(re.sub(r'\d', '', ref)) if ref else len(cells)
            kind = cell.get('t')
            value_node = cell.find('m:v', ns)
            if kind == 's' and value_node is not None:
                value = shared[int(value_node.text)]
            elif kind == 'inlineStr':
                value = ''.join(t.text or '' for t in cell.iter(f'{{{ns["m"]}}}t'))
            else:
                value = value_node.text if value_node is not None and value_node.text else ''
            cells[col] = value.strip()
        width = max(cells) + 1 if cells else 0
        rows.append([cells.get(i, '') for i in range(width)])
    return rows


def _col_index(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch.upper()) - 64
    return n - 1


# ---------- 解析 ----------

def _find_header(rows: list[list[str]], profile: dict) -> tuple[int, dict[str, int]]:
    columns = profile['columns']
    required = (profile.get('header') or {}).get('required') or ['occurred_at', 'amount']
    for index, row in enumerate(rows[:200]):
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
    raise FlowError(f'没找到表头（需要{required}）；确认是原始导出文件，或检查配置{profile["name"]}')


def parse_table(path: Path, profile: dict) -> dict:
    rows = read_rows(path, profile)
    header_index, mapping = _find_header(rows, profile)
    preamble = '\n'.join(','.join(r) for r in rows[:header_index])
    period = _period(preamble, profile)
    dmap = profile.get('direction_map') or {}
    skip = profile.get('skip_status') or []
    tz_note = profile.get('timezone', '+08:00')
    records, skipped, skipped_revisions = [], {}, []
    for offset, row in enumerate(rows[header_index + 1:], start=header_index + 2):
        cell = lambda name: row[mapping[name]].strip() if name in mapping and mapping[name] < len(row) else ''  # noqa: E731
        when = parse_time(cell('occurred_at')) or excel_time(cell('occurred_at'))
        if not when:
            continue  # 表尾合计、说明行
        status = cell('status')
        hit = next((s for s in skip if s and s in status), None)
        direction, amount = _direction_amount(cell, dmap, 'direction' in mapping)
        if amount is None:
            reason = hit or '金额无法识别'
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        record = {
            'locator': f'第{offset}行',
            'occurred_at': iso(when), 'time_basis': profile.get('time_basis', '交易时间'),
            'direction': direction, 'amount': str(amount), 'currency': cell('currency') or profile.get('currency', 'CNY'),
            'funding_text': mask_digits(cell('funding_text') or profile.get('funding_default', '')),
            'counterparty': mask_digits(cell('counterparty')),
            'counterparty_tail4': tail4(cell('counterparty_account')) if cell('counterparty_account') else '',
            'description': mask_digits(cell('description')), 'status': status,
            'txn_ref': norm_ref(cell('txn_ref')), 'merchant_order_ref': norm_ref(cell('merchant_order_ref')),
            'platform_order_ref': norm_ref(cell('platform_order_ref')), 'bank_ref': norm_ref(cell('bank_ref')),
            'balance_after': _fmt_balance(cell('balance_after')),
            'kind': _kind(profile, {name: cell(name) for name in mapping}),
            'note': mask_digits(cell('note')),
        }
        for key in ('txn_ref', 'merchant_order_ref', 'platform_order_ref', 'bank_ref'):
            if record[key] in {'/', '-'}:
                record[key] = ''
        if hit:
            skipped[hit] = skipped.get(hit, 0) + 1
            if record['txn_ref'] or record['bank_ref']:
                skipped_revisions.append(record)
        else:
            records.append(record)
    return {'records': records, 'skipped': skipped, 'skipped_revisions': skipped_revisions, 'period_start': period[0], 'period_end': period[1],
            'period_basis': 'declared' if all(period) else 'inferred' if records else 'unknown',
            'timezone': tz_note, 'count_check': _count_check(preamble, profile, len(records) + sum(skipped.values()))}


def excel_time(text: str):
    """XLSX里存成序号的日期时间（1900日期系统），按北京时间解读，精确到秒。"""
    if not re.fullmatch(r'\d{5}(\.\d+)?', text or ''):
        return None
    from datetime import datetime, timedelta
    from ..store import BEIJING
    moment = datetime(1899, 12, 30) + timedelta(days=float(text))
    return (moment + timedelta(microseconds=500000)).replace(microsecond=0, tzinfo=BEIJING)


def _count_check(preamble: str, profile: dict, parsed: int) -> dict:
    """账单开头声明的笔数（如“共976笔记录”）对解析到的笔数（含过滤掉的）。"""
    pattern = profile.get('count_regex')
    match = re.search(pattern, preamble) if pattern else None
    if not match:
        return {'declared': None, 'parsed': parsed, 'ok': None}
    declared = int(match.group(1))
    return {'declared': declared, 'parsed': parsed, 'ok': declared == parsed}


def _direction_amount(cell, dmap: dict, has_direction: bool):
    if cell('debit') or cell('credit'):
        debit, credit = money(cell('debit')), money(cell('credit'))
        if debit:
            return '支出', abs(debit)
        if credit:
            return '收入', abs(credit)
        return '不计收支', None
    amount = money(cell('amount'))
    raw = cell('direction')
    if has_direction:
        direction = dmap.get(raw, dmap.get('*', '不计收支'))
    elif amount is not None:
        direction = '支出' if amount < 0 else '收入'
    else:
        direction = '不计收支'
    return direction, abs(amount) if amount is not None else None


def _kind(profile: dict, cells: dict) -> str:
    for rule in profile.get('kind_rules') or []:
        if rule.get('contains') and rule['contains'] in cells.get(rule.get('field', 'kind_text'), ''):
            return rule['kind']
    return profile.get('default_kind', '消费')


def _period(text: str, profile: dict) -> tuple[str, str]:
    pattern = profile.get('period_regex')
    match = re.search(pattern, text) if pattern else None
    return (match.group(1)[:10], match.group(2)[:10]) if match else ('', '')


def _fmt_balance(text: str) -> str:
    value = money(text)
    return '' if value is None else str(value)  # 0.00也要保留，不能当空
