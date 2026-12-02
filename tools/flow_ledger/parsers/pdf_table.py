"""按JSON配置读PDF明细表（银行流水、交易流水证明等）：用`pdftotext -tsv`取每个词的坐标，按表头定列。

配置与表格账单相同（columns、direction_map、kind_rules、skip_status…），另加：
  format: "pdf_table"
  header_min_hits：一行里至少有几个表头词才算表头（缺省3）；
  row_start：每条记录第一列的正则（缺省是日期），不匹配的行并到上一条（单元格折行）；
  stop_markers：遇到这些字样的行就结束本页表格（合计、说明等）；
  column_starts：{逻辑名: 列起点横坐标}，以"_"开头的名字是不要的列；模板固定的银行PDF用它分列最准，
                 不给时按相邻表头词中心的中点分列；
  continuation："previous"（缺省，折行并到上一条）或"nearest"（并到上下最近的一条；离表头更近的丢掉，
                 招行对手信息上下包着日期行时用）；
  split_counterparty_account：对手信息里混着账号时拆出尾号；
  header_band：表头下方多少像素内的行算表头（英文表头、第二行表头），丢掉；
  line_tolerance：纵坐标相差多少像素以内算同一行（缺省2）；
  totals_regex：{"支出": 正则, "收入": 正则}，表头合计和解析合计核对；
  institution、institution_name、account_kind、account_regex：从表头卡号取尾号，导入时自动对到或登记账户。
解析结果带balance_check：按余额列逐条核对，断点数为0说明没有漏行串列。
amount带正负号时负数为支出；也可用debit、credit两列。
"""
from __future__ import annotations

import csv
import io
import re
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path

from ..store import FlowError, iso, mask_digits, money, norm_ref, parse_time, tail4
from . import Parser
from .table import LOGICAL

DATE = r'^\d{4}[-/.年]?\d{2}[-/.月]?\d{2}'


def parser_from_profile(profile: dict, origin: str) -> Parser:
    for key in ('name', 'version', 'channel', 'columns'):
        if not profile.get(key):
            raise FlowError(f'{origin}: 缺少{key}')
    unknown = {c for c in profile['columns'] if not c.startswith('_')} - set(LOGICAL) - {'time'}
    if unknown:
        raise FlowError(f'{origin}: 未知列名{sorted(unknown)}')
    markers = (profile.get('detect') or {}).get('any_line_contains') or []

    def detect(path: Path, text: str) -> bool:
        return path.suffix.lower() == '.pdf' and bool(markers) and any(m in text for m in markers)

    return Parser(name=profile['name'], version=str(profile['version']), channel=profile['channel'],
                  kind=profile.get('kind', '账单导出'), detect=detect, parse=lambda p: parse_pdf(p, profile),
                  origin=origin, profile=profile)


def pdf_words(path: Path) -> str:
    exe = shutil.which('pdftotext')
    if not exe:
        raise FlowError('读PDF明细需要pdftotext（poppler）')
    proc = subprocess.run([exe, '-tsv', str(path), '-'], capture_output=True)
    if proc.returncode != 0:
        raise FlowError(f'pdftotext读不了{path.name}：{proc.stderr.decode("utf-8", "replace")[:120]}')
    return proc.stdout.decode('utf-8', 'replace')


def pdf_head_text(path: Path, limit: int = 60) -> str:
    exe = shutil.which('pdftotext')
    if not exe:
        return ''
    proc = subprocess.run([exe, '-l', '1', '-layout', str(path), '-'], capture_output=True)
    return '\n'.join(proc.stdout.decode('utf-8', 'replace').splitlines()[:limit])


def lines_from_tsv(tsv: str, tolerance: float = 2.0) -> list[dict]:
    """TSV词 → 行：每页按纵坐标排序，和当前行首词相差不超过tolerance像素的算同一行，行内按横坐标排。
    不能按字高分档：数字和汉字字高不同，会把相邻两行拼在一起。"""
    pages = defaultdict(list)
    for row in csv.DictReader(io.StringIO(tsv), delimiter='\t', quoting=csv.QUOTE_NONE):
        text = (row.get('text') or '').strip()
        if row.get('level') != '5' or not text or text.startswith('###'):
            continue
        left, top, width = float(row['left']), float(row['top']), float(row['width'])
        pages[int(row['page_num'])].append({'x0': left, 'x1': left + width, 'xc': left + width / 2, 'top': top,
                                            'text': text})
    out = []
    for page in sorted(pages):
        current = None
        for w in sorted(pages[page], key=lambda w: (w['top'], w['x0'])):
            if current and w['top'] - current['top'] <= tolerance:
                current['words'].append(w)
            else:
                current = {'page': page, 'top': w['top'], 'words': [w]}
                out.append(current)
    for line in out:
        line['words'].sort(key=lambda w: w['x0'])
        line['text'] = ''.join(w['text'] for w in line['words'])
    return out


def _header_columns(line: dict, profile: dict) -> list[tuple[str, float]] | None:
    hits = []
    for field, labels in profile['columns'].items():
        for w in line['words']:
            if any(label == w['text'] or (len(label) >= 2 and w['text'].startswith(label)) for label in labels):
                hits.append((field, w['xc']))
                break
    if len(hits) >= int(profile.get('header_min_hits', 3)):
        return sorted(hits, key=lambda h: h[1])
    return None


def _join(a: str, b: str) -> str:
    """拼单元格：两边都是英文字母或数字时加空格（英文对手名、日期加时间），中文直接接。"""
    if a and b and re.match(r'[A-Za-z0-9]', a[-1]) and re.match(r'[A-Za-z0-9]', b[0]):
        return f'{a} {b}'
    return a + b


def _assign(words: list[dict], cols: list[tuple[str, float]], starts: list[tuple[str, float]] | None) -> dict[str, str]:
    """词→列。给了column_starts按左边起点分（模板固定的银行PDF更准）；否则按表头中心的中点分。"""
    cells: dict[str, str] = {}
    if starts:
        for w in words:
            field = next((f for f, x in reversed(starts) if w['x0'] + 1 >= x), starts[0][0])
            cells[field] = _join(cells.get(field, ''), w['text'])
    else:
        bounds = [(cols[i][1] + cols[i + 1][1]) / 2 for i in range(len(cols) - 1)]
        for w in words:
            field = cols[sum(1 for b in bounds if w['xc'] > b)][0]
            cells[field] = _join(cells.get(field, ''), w['text'])
    return cells


def table_rows(lines: list[dict], profile: dict) -> list[dict]:
    """找表头→表体：首列匹配row_start的行是一条记录，其余是折行，按continuation并到上一条或最近一条。"""
    start = re.compile(profile.get('row_start') or DATE)
    stops = profile.get('stop_markers') or []
    starts = sorted(profile['column_starts'].items(), key=lambda kv: kv[1]) if profile.get('column_starts') else None
    nearest = profile.get('continuation', 'previous') == 'nearest'
    rows: list[dict] = []
    region: list[dict] = []

    def flush(header_top):
        anchors = []
        for line in region:
            cells = _assign(line['words'], cols, starts)
            first = cells.get(first_field, '')
            if start.search(first):
                anchors.append({'top': line['top'], 'parts': [(line['top'], cells)], 'page': line['page']})
            elif anchors and not nearest:
                anchors[-1]['parts'].append((line['top'], cells))
            elif nearest:
                anchors.append({'top': line['top'], 'parts': [(line['top'], cells)], 'pending': True})
        real = [a for a in anchors if not a.get('pending')]
        for a in anchors:
            if not a.get('pending'):
                continue
            best = min(real, key=lambda r: abs(r['top'] - a['top']), default=None)
            if best is None or abs(header_top - a['top']) < abs(best['top'] - a['top']):
                continue  # 离表头更近的是表头的英文或第二行，丢掉
            best['parts'].extend(a['parts'])
        for a in real:
            merged: dict[str, str] = {}
            for _, cells in sorted(a['parts'], key=lambda p: p[0]):
                for k, v in cells.items():
                    merged[k] = _join(merged.get(k, ''), v)
            rows.append({**{k: v for k, v in merged.items() if not k.startswith('_')}, '_locator': f'第{a["page"]}页'})

    cols, first_field, header_top, page = None, '', 0.0, None
    for line in lines:
        if line['page'] != page:
            if cols:
                flush(header_top)
            page, cols, region = line['page'], None, []
        header = _header_columns(line, profile)
        if header:
            if cols:
                flush(header_top)
            cols, header_top, region = header, line['top'], []
            first_field = starts[0][0] if starts else cols[0][0]
            continue
        if not cols:
            continue
        if any(m in line['text'] for m in stops):
            flush(header_top)
            cols, region = None, []
            continue
        if line['top'] - header_top < float(profile.get('header_band', 0)):
            continue  # 表头下方的英文或第二行表头
        region.append(line)
    if cols:
        flush(header_top)
    return rows


def statement_account(head: str, profile: dict) -> dict | None:
    """从明细表头取本账户卡号尾号（只留末四位），供导入时自动对到账户。"""
    pattern = profile.get('account_regex')
    match = re.search(pattern, head or '') if pattern else None
    if not match:
        return None
    return {'code': profile.get('institution', ''), 'institution': profile.get('institution_name', ''),
            'kind': profile.get('account_kind', '借记卡'), 'tail4': match.group(1)[-4:]}


def parse_pdf(path: Path, profile: dict, tsv: str | None = None, head: str | None = None) -> dict:
    rows = table_rows(lines_from_tsv(tsv if tsv is not None else pdf_words(path),
                                     float(profile.get('line_tolerance', 2.0))), profile)
    head_text = head if head is not None else (pdf_head_text(path) if tsv is None else '')
    dmap = profile.get('direction_map') or {}
    skip = profile.get('skip_status') or []
    records, skipped, skipped_revisions = [], {}, []
    for n, row in enumerate(rows, 1):
        cell = lambda k: (row.get(k) or '').strip()  # noqa: E731
        stamp = re.sub(r'(\d{4}-\d{2}-\d{2})\s*(\d{2}:\d{2}(:\d{2})?)', r'\1 \2', cell('occurred_at'))
        when = parse_time(f'{stamp} {cell("time")}'.strip()) or parse_time(stamp[:10])
        if not when:
            continue
        status = cell('status')
        hit = next((s for s in skip if s and s in status), None)
        direction, amount = _direction_amount(cell, dmap, profile)
        if amount is None:
            reason = hit or '金额无法识别'
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        record = {
            'locator': f'{row["_locator"]}第{n}条', 'occurred_at': iso(when),
            'time_basis': profile.get('time_basis', '记账日'), 'direction': direction, 'amount': str(amount),
            'currency': cell('currency') or profile.get('currency', 'CNY'),
            'funding_text': mask_digits(cell('funding_text') or profile.get('funding_default', '')),
            'counterparty': _counterparty_name(cell('counterparty'), profile),
            'counterparty_tail4': tail4(cell('counterparty_account') or _long_digits(cell('counterparty'))),
            'description': mask_digits(cell('description')), 'status': status,
            'txn_ref': norm_ref(cell('txn_ref')), 'merchant_order_ref': norm_ref(cell('merchant_order_ref')),
            'platform_order_ref': '', 'bank_ref': norm_ref(cell('bank_ref')),
            'balance_after': _fmt_balance(cell('balance_after')),
            'kind': _kind(profile, row), 'note': mask_digits(cell('note'))}
        if hit:
            skipped[hit] = skipped.get(hit, 0) + 1
            if record['txn_ref'] or record['bank_ref']:
                skipped_revisions.append(record)
        else:
            records.append(record)
    dates = sorted(r['occurred_at'][:10] for r in records)
    return {'records': records, 'skipped': skipped, 'skipped_revisions': skipped_revisions, 'period_start': dates[0] if dates else '',
            'period_end': dates[-1] if dates else '', 'timezone': profile.get('timezone', '+08:00'),
            'period_basis': 'inferred' if dates else 'unknown',
            'balance_check': balance_check(records), 'statement_account': statement_account(head_text, profile),
            'total_check': total_check(head_text, profile, records)}


def total_check(head: str, profile: dict, records: list[dict]) -> dict | None:
    """明细表头写了总支出、总收入时（建行），和解析出的合计逐分核对。"""
    patterns = profile.get('totals_regex') or {}
    if not patterns:
        return None
    out = {}
    for direction, pattern in patterns.items():
        match = re.search(pattern, head or '')
        declared = money(match.group(1)) if match else None
        parsed = sum((money(r['amount']) for r in records if r['direction'] == direction), money('0'))
        out[direction] = {'declared': str(declared) if declared is not None else None, 'parsed': str(parsed),
                          'ok': None if declared is None else declared == parsed}
    return out


def balance_check(records: list[dict]) -> dict:
    """余额连续性：按明细原顺序（正序或倒序取断点少的），上一条余额±本条金额应等于本条余额。
    断点说明漏行、串列或金额方向读错；没有余额列时返回checked=0。"""
    rows = [r for r in records if r.get('balance_after')]
    if len(rows) < 2:
        return {'checked': 0, 'breaks': 0, 'order': '', 'first_breaks': []}

    def run(seq):
        breaks = []
        for prev, cur in zip(seq, seq[1:]):
            delta = money(cur['amount']) * (1 if cur['direction'] == '收入' else -1)
            if money(prev['balance_after']) + delta != money(cur['balance_after']):
                breaks.append(cur['locator'])
        return breaks
    forward, backward = run(rows), run(list(reversed(rows)))
    breaks, order = (forward, '正序') if len(forward) <= len(backward) else (backward, '倒序')
    return {'checked': len(rows) - 1, 'breaks': len(breaks), 'order': order, 'first_breaks': breaks[:5]}


def _long_digits(text: str) -> str:
    runs = re.findall(r'\d{8,}', text or '')
    return runs[-1] if runs else ''


def _counterparty_name(text: str, profile: dict) -> str:
    """对手信息里混着账号时（招行、建行）拆掉账号，只留名称；账号尾号另存。"""
    if profile.get('split_counterparty_account'):
        text = re.sub(r'\d{8,}', '', text or '').replace('/', ' ').strip()
    return mask_digits(re.sub(r'\s+', ' ', text or '').strip())


def _direction_amount(cell, dmap, profile):
    if cell('debit') or cell('credit'):
        debit, credit = money(cell('debit')), money(cell('credit'))
        if debit:
            return '支出', abs(debit)
        if credit:
            return '收入', abs(credit)
        return '不计收支', None
    amount = money(cell('amount'))
    if amount is None:
        return '不计收支', None
    if cell('direction') and dmap:
        return dmap.get(cell('direction'), dmap.get('*', '不计收支')), abs(amount)
    return ('支出' if amount < 0 else '收入'), abs(amount)


def _kind(profile, row):
    for rule in profile.get('kind_rules') or []:
        if rule.get('contains') and rule['contains'] in (row.get(rule.get('field', 'description')) or ''):
            return rule['kind']
    return profile.get('default_kind', '消费')


def _fmt_balance(text: str) -> str:
    value = money(text)
    return '' if value is None else str(value)  # 0.00也要保留，不能当空
