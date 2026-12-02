"""从同案学校打印正文、样式和条码导出 A4 PDF。"""
import argparse
from collections import Counter
import hashlib
import html
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


# 旧计划只存面板编号，当时经办端将第三、四栏理解为交通和注册费。
# 留下旧计划的申报意图，避免它在升级后被自动解释成两种补助。
LEGACY_INTENT = {'11244': '国际旅费', '11245': '境外住宿费', '11246': '交通费',
                 '11247': '会议注册费', '11249': '其他费用'}
VISIBLE_CATEGORIES = {'11244': '国际旅费', '11245': '境外住宿费', '11246': '伙食补助',
                      '11247': '公杂补助', '11249': '其他费用'}


def intended_category(item):
    return item['category'] if 'category' in item else LEGACY_INTENT[item['form']]


class ExpenseTableReader(HTMLParser):
    """Read only the school's five-column expense table, ignoring surrounding layout."""

    header = ['序号', '费用项', '币种信息', '外币金额', '折合人民币金额']

    def __init__(self):
        super().__init__()
        self.tables = []
        self.matches = []

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self.tables.append({'rows': [], 'row': None, 'cell': None})
        elif self.tables:
            table = self.tables[-1]
            if tag == 'tr':
                table['row'] = []
            elif tag in ('td', 'th') and table['row'] is not None:
                table['cell'] = []

    def handle_data(self, data):
        if self.tables and self.tables[-1]['cell'] is not None:
            self.tables[-1]['cell'].append(data)

    def handle_endtag(self, tag):
        if not self.tables:
            return
        table = self.tables[-1]
        if tag in ('td', 'th') and table['cell'] is not None:
            table['row'].append(''.join(table['cell']).strip())
            table['cell'] = None
        elif tag == 'tr' and table['row'] is not None:
            table['rows'].append(table['row'])
            table['row'] = None
        elif tag == 'table':
            self.tables.pop()
            for index, row in enumerate(table['rows']):
                if row == self.header:
                    self.matches.append(table['rows'][index + 1:])


def check_expenses(body, items):
    expected = Counter((intended_category(item), item['amount']) for item in items)
    reader = ExpenseTableReader()
    reader.feed(body)
    reader.close()
    if len(reader.matches) != 1:
        return {'verified': False, 'reason': '未找到唯一费用明细表'}
    printed = Counter()
    for row in reader.matches[0]:
        if len(row) != 5 or not row[0].isdigit():
            return {'verified': False, 'reason': '费用明细行结构变化'}
        if not row[3] and not row[4]:
            continue  # 学校为未报销科目预印空行。
        amount = row[4].replace(',', '')
        if not re.fullmatch(r'\d+\.\d{2}', amount):
            return {'verified': False, 'reason': '人民币金额格式变化'}
        printed[(row[1], amount)] += 1
    return {'verified': bool(expected) and expected == printed,
            'expected_only': sorted((expected - printed).elements()),
            'printed_only': sorted((printed - expected).elements())}


def export(receipt_path, output=None, inspector=None, *, plan_path=None, review_copy=False, keep_approval_together=False):
    receipt = json.loads(receipt_path.read_bytes())
    source = receipt_path.with_suffix('.private-content.json').read_bytes()
    if (receipt.get('state') not in {'legacy_print_content_returned', 'legacy_print_content_requires_review'}
            or not receipt.get('school_barcode_verified')
            or hashlib.sha256(source).hexdigest() != receipt.get('content_sha256')):
        raise ValueError('须使用学校打印正文和完整条码的同案回执')
    package = json.loads(source)
    if package['order_id'] != receipt['order_id'] or not package['school_barcode_verified']:
        raise ValueError('学校条码与打印订单不一致')
    body = package['html']
    audit = package.get('expense_check')
    if plan_path:
        plan_bytes = plan_path.read_bytes()
        if hashlib.sha256(plan_bytes).hexdigest() != receipt.get('plan_sha256'):
            raise ValueError('费用计划与学校打印回执不一致')
        audit = check_expenses(body, json.loads(plan_bytes)['items'])
    if not audit:
        raise ValueError('旧打印回执须通过 --plan 指定同单费用计划，核对学校打印科目')
    if output is None:
        return {'order_id': package['order_id'], 'expense_check': audit}
    if audit.get('verified') is not True:
        expected = sorted(row[1] for row in audit.get('expected_only', []))
        printed = sorted(row[1] for row in audit.get('printed_only', []))
        if not (review_copy and '待核' in output.stem and expected and expected == printed):
            raise ValueError('学校打印科目或金额与费用计划不符，请用 --check-only 核对明细')
    if inspector:
        if not re.fullmatch(r'[A-Za-z0-9]{3,24} [\u3400-\u9fff·]{2,20}',inspector):
            raise ValueError('验收人须为本案确认的工号和姓名')
        slot = r'(验收人\s*[（(]工号\+姓名[）)]\s*[：:]\s*</td>\s*<td\b[^>]*>)(\s*</td>)'
        body, count = re.subn(slot,lambda m:m[1]+html.escape(inspector)+m[2],body)
        if count != 1:
            raise ValueError('学校打印单未找到唯一空白验收人姓名栏')
    policy = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; font-src data:"
    css = package['school_print_styles']
    # Keep the school's approval header with its signing cells on the same sheet.
    approval_css = (
        '@media print{div.table-c>table:has(>tbody>tr:first-child>td:last-child.td-bold'
        '[colspan="3"][style="width:30%"]){break-inside:avoid}}'
        if keep_approval_together else ''
    )
    document = (f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                f'<meta http-equiv="Content-Security-Policy" content="{policy}">'
                f'<style>{css}</style><style>@page{{size:A4;margin:10mm}}'
                '@media print{.Noprint{display:none!important}body{-webkit-print-color-adjust:exact;'
                f'print-color-adjust:exact}}}}{approval_css}</style></head><body style="margin-left:auto;margin-right:auto">'
                f'<div id="printContent" align="right">{body}</div></body></html>')
    installed = [shutil.which('chromium'),shutil.which('google-chrome'),
                 '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
                 '/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge']
    chrome = next((x for x in installed if x and Path(x).is_file()), None)
    if not chrome:
        raise ValueError('本机缺少可用的 Chromium 打印程序')
    if output.exists():
        raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as work:
        folder = Path(work)
        page, rendered = folder/'school.html', folder/'school.pdf'
        page.write_text(document, encoding='utf-8')
        subprocess.run([chrome,'--headless','--disable-gpu','--disable-extensions','--disable-background-networking',
                        '--no-pdf-header-footer','--user-data-dir='+str(folder/'profile'),
                        '--print-to-pdf='+str(rendered),page.as_uri()],stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL,check=True,timeout=60)
        data = rendered.read_bytes()
        if not data.startswith(b'%PDF-') or b'%%EOF' not in data[-64:]:
            raise ValueError('打印未生成完整PDF')
        # 同目录硬链接排他发布，保证并发或中途失败时不会留下半份文件。
        with tempfile.NamedTemporaryFile(dir=output.parent,delete=False) as staged:
            tmp=Path(staged.name)
            try:
                staged.write(data)
                staged.flush()
                os.fsync(staged.fileno())
                os.link(tmp,output)
            finally:
                tmp.unlink(missing_ok=True)
    return {'order_id': package['order_id'], 'pdf': str(output), 'filled_inspector': inspector,
            'source_sha256': receipt['content_sha256'], 'expense_check': audit,
            'review_copy': audit.get('verified') is not True}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt',required=True,type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--output',type=Path)
    action.add_argument('--check-only',action='store_true')
    parser.add_argument('--plan',type=Path,help='旧打印回执须指定原冻结计划')
    parser.add_argument('--review-copy',action='store_true',help='仅科目名称有差异时，按学校原样导出，文件名须含“待核”')
    parser.add_argument('--inspector',help='可选，仅在学校空白验收人姓名栏预填工号和姓名')
    parser.add_argument('--keep-approval-together',action='store_true',help='仅调整分页，避免审批栏表头与签字栏分在两页')
    args = parser.parse_args()
    result = export(args.receipt, args.output, args.inspector, plan_path=args.plan, review_copy=args.review_copy,
                    keep_approval_together=args.keep_approval_together)
    print(json.dumps(result, ensure_ascii=False))
    if args.check_only and not result['expense_check']['verified']:
        raise SystemExit(2)
