"""审批后报销单的导出：选单、单张打印取回、本地缓存、合并成一个PDF。"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import os
import re
import uuid

from finance_page_session import BatchError, PageError
from run_report import PRINT_STAGES, PROCESSED_TEXT

CHUNK = 512 * 1024
MAX_BYTES = 64 * 1024 * 1024
PRINT_TIMEOUT = 75
PROCESSED_RESULT = '已处理，未打印'
MODES = {False: ('审批单', '学校报销单（审批页）'), True: ('含发票', '报销单加发票等附件')}


# 按错误类型给出能照做的下一步；匹配不上的走兜底，保留原文交维护人。
FAILURE_RULES = (
    (r'BRIDGE_UNAVAILABLE', 'Edge没打开、报销扩展没连上或页面不响应', '打开Edge并确认已登录财务系统后重跑，已取得的单不会重打'),
    (r'REQUEST_UNKNOWN|PAGE_CALL_TIMEOUT|状态丢失', '学校接口超时或没有响应', '重跑会补这一单；连续出现先确认财务系统是否在维护'),
    (r'AMBIGUOUS_SCHOOL_RESPONSE', '学校返回了工具不认识的提示，这一单没有打印', '看“原话”；不确定就到财务系统手动打印这一单对照'),
    (r'DEFINITION_CHANGED|CONTRACT|LIST_INIT|TEMPLATE|COLUMNS|QUERY_DEFINITION', '学校系统的页面或接口定义变了', '需要更新工具，把最近结果.json发给维护人'),
    (r'BILL_OWNER_MISMATCH|ROW_OWNER', '这一单不属于当前登录账号', '确认Edge里登录的账号是否正确'),
    (r'UNIQUE_BILL_REQUIRED', '学校按单号查询结果不唯一', '到财务系统按单号查一下这张单'),
    (r'CHUNK|DIGEST|PDF_UNREADABLE|INVALID_PDF', 'PDF传输或校验没通过，文件未采用', '重跑会重新取这一单'),
    (r'PRINT_UNCONFIRMED|OPTION_NOT_CONFIRMED|PRINT_INIT_REJECTED', '学校没有确认打印步骤完成', '重跑；重复出现就到财务系统手动打印这一单对照'),
)


def explain_failure(text):
    for pattern, reason, next_step in FAILURE_RULES:
        if re.search(pattern, text):
            return reason, next_step
    return '未归类的错误', '把最近结果.json发给维护人'


def money_text(value):
    cleaned = str(value or '').replace(',', '').strip()
    if not re.fullmatch(r'\d+(?:\.\d{1,2})?', cleaned):
        raise BatchError('金额格式异常：' + str(value))
    return '%.2f' % float(cleaned)


def is_approved(row):
    # lc_finish是学校流程结束标记，比状态文字稳定：同为“T”的状态名有审批完成、已预约待投递、支付完成等。
    return row.get('t.lc_finish') == 'T'


def is_processed(row):
    # 财务已处理完的单学校不再打印，也不需要打印；直接跳过，不去碰学校接口。
    return row.get('t.status') == '30' or '支付完成' in (row.get('t.status_name') or '')


def select_bills(rows, *, since=None, until=None, serials=None, limit=None):
    chosen = [r for r in rows if is_approved(r)]
    if serials:
        wanted = set(serials)
        missing = wanted - {r['t.serial_no'] for r in chosen}
        if missing:
            raise BatchError('这些单号不在“审批完成”列表里：' + ','.join(sorted(missing)))
        chosen = [r for r in chosen if r['t.serial_no'] in wanted]
    if since:
        chosen = [r for r in chosen if r.get('t.req_date', '') >= since]
    if until:
        chosen = [r for r in chosen if r.get('t.req_date', '') <= until]
    chosen.sort(key=lambda r: (r.get('t.req_date', ''), r['t.serial_no']))
    return chosen[:limit] if limit else chosen


def safe_name(text, limit=60):
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', ' ', str(text or '')).strip()
    return cleaned[:limit].strip() or '未命名'


def stamp_key(row, full):
    # 流程结束后审批页已定稿，状态从待投递变支付完成不该再打一次，否则学校打印次数白白累加。
    return {'serial': row['t.serial_no'], 'mode': MODES[full][0], 'amount': row.get('t.total_amt'), 'summary': row.get('t.abst')}


class Cache:
    """逐单PDF缓存：单号、金额、摘要都没变才复用，避免重复累加学校打印次数。"""

    def __init__(self, root, full):
        self.folder = root / '逐单' / MODES[full][0]
        self.folder.mkdir(parents=True, exist_ok=True)
        self.index_path = self.folder / '索引.json'
        self.index = json.loads(self.index_path.read_text(encoding='utf-8')) if self.index_path.exists() else {}

    def get(self, row, full):
        item = self.index.get(row['t.serial_no'])
        if not item or item.get('key') != stamp_key(row, full):
            return None
        path = self.folder / item['file']
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != item['sha256']:
            return None
        return {**item, 'path': path}

    def put(self, row, full, raw, pages, serial_seen):
        name = '%s_%s.pdf' % (row['t.serial_no'], safe_name(row.get('t.abst')))
        target = self.folder / name
        temporary = target.with_name('.' + uuid.uuid4().hex + '.part')
        temporary.write_bytes(raw)
        os.replace(temporary, target)
        item = {'file': name, 'sha256': hashlib.sha256(raw).hexdigest(), 'pages': pages, 'serial_seen': serial_seen,
                'key': stamp_key(row, full), 'exported_at': dt.datetime.now().isoformat(timespec='seconds')}
        self.index[row['t.serial_no']] = item
        temporary = self.index_path.with_name('.' + uuid.uuid4().hex + '.part')
        temporary.write_text(json.dumps(self.index, ensure_ascii=False, indent=1), encoding='utf-8')
        os.replace(temporary, self.index_path)
        return {**item, 'path': target}


def pymupdf():
    try:
        import pymupdf as module
    except ImportError:
        import fitz as module
    return module


def inspect_pdf(raw, serial):
    fitz = pymupdf()
    with fitz.open(stream=raw, filetype='pdf') as document:
        if document.needs_pass or document.page_count < 1:
            raise PageError('PDF_UNREADABLE')
        return document.page_count, serial in document[0].get_text()


def _download(page, base, meta):
    """按块取回页面里已生成的PDF，逐块和整文件都核SHA。"""
    size = meta['size']
    buffer = bytearray()
    for offset in range(0, size, CHUNK):
        length = min(CHUNK, size - offset)
        chunk = page.call('reimbursementPrintApi', {**base, 'action': 'chunk', 'offset': offset, 'length': length}, 30)
        raw = base64.b64decode(chunk['base64'])
        if len(raw) != length or hashlib.sha256(raw).hexdigest() != chunk['chunk_sha256']:
            raise PageError('PDF_CHUNK_MISMATCH')
        buffer.extend(raw)
    raw = bytes(buffer)
    if hashlib.sha256(raw).hexdigest() != meta['sha256'] or raw[:5] != b'%PDF-':
        raise PageError('PDF_DIGEST_MISMATCH')
    page.call('reimbursementPrintApi', {**base, 'action': 'finish'}, 15)
    return raw


def _failed_stage(page, base):
    """打印链异常时页面还留着进度，读出来才知道卡在哪一步、最后一个请求是什么。"""
    try:
        status = page.call('reimbursementPrintApi', {'action': 'status', 'case_id': base['case_id'], 'serial': base['serial'],
                                                     'expected_userid': base['expected_userid']}, 10)
    except Exception:
        return '发起打印', ''
    session = status.get('session') or {}
    requests = session.get('requests') or []
    last = requests[-1] if requests else {}
    trace = ' '.join(str(x) for x in (last.get('endpoint'), last.get('status'), last.get('http_status')) if x not in (None, ''))
    return PRINT_STAGES.get(session.get('phase'), '发起打印'), trace


def _begin(page, base):
    try:
        return page.call('reimbursementPrintApi', {**base, 'action': 'begin'}, PRINT_TIMEOUT)
    except PageError as error:
        if 'PENDING' not in str(error):
            stage, trace = _failed_stage(page, base)
            raise PageError(str(error), stage, trace) from error
        # 上次异常中断的页面标记；此处尚未对本单发起任何学校请求。
        page.reset_print_state()
        return page.call('reimbursementPrintApi', {**base, 'action': 'begin'}, PRINT_TIMEOUT)


def export_one(page, uid, row, full, say):
    serial = row['t.serial_no']
    base = {'case_id': 'bill-batch', 'serial': serial, 'expected_userid': uid, 'include_invoice_attachments': full,
            'expected_amount': money_text(row['t.total_amt']), 'expected_summary': row['t.abst'],
            'session_token': uuid.uuid4().hex, 'max_bytes': MAX_BYTES, 'max_chunk': CHUNK}
    meta = _begin(page, base)
    if meta.get('kind') == 'school_print_rejected':
        message = meta.get('school_message') or '学校拒绝打印'
        if PROCESSED_TEXT.search(message):
            return {'processed': message}
        return {'rejected': message, 'stage': PRINT_STAGES.get(meta.get('rejected_at'), '学校打印检查'), 'code': meta.get('rejection_code')}
    if meta.get('kind') != 'system_formal_print' or meta.get('final_print_verified') is not True:
        raise PageError('PRINT_UNCONFIRMED', '学校生成PDF')
    try:
        raw = _download(page, base, meta)
    except PageError as error:
        raise PageError(str(error), error.stage or '传输PDF') from error
    try:
        pages, seen = inspect_pdf(raw, serial)
    except PageError as error:
        raise PageError(str(error), 'PDF校验') from error
    return {'raw': raw, 'pages': pages, 'serial_seen': seen}


def merge(entries, target):
    fitz = pymupdf()
    document = fitz.open()
    toc = []
    try:
        for entry in entries:
            with fitz.open(entry['path']) as source:
                entry['start_page'] = document.page_count + 1
                toc.append([1, '%s %s' % (entry['serial'], entry['summary']), entry['start_page']])
                document.insert_pdf(source)
        document.set_toc(toc)
        raw = document.tobytes(garbage=3, deflate=True)
        pages = document.page_count
    finally:
        document.close()
    expected = sum(entry['pages'] for entry in entries)
    if pages != expected:
        raise BatchError('合并后页数%d与逐单合计%d不一致，未发布' % (pages, expected))
    temporary = target.with_name('.' + uuid.uuid4().hex + '.part')
    temporary.write_bytes(raw)
    os.replace(temporary, target)
    return pages, hashlib.sha256(raw).hexdigest()
