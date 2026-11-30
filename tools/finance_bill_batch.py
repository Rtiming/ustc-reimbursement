#!/usr/bin/env python3
"""批量导出审批后的报销单，批量抄录挂单信息。

两种导出都合成一个PDF：默认只取审批单（学校isPrint=N），--含发票时取学校生成的
报销单加发票等附件（isPrint=Y）。财务已处理的单不打印，只在清单里标明。挂单清单只读，输出Excel。

走学校固定HTTP接口，不点击、不导航；每次打印学校都会累加“打印次数”，
所以逐单PDF按状态缓存，重复运行不会重复打印。有问题的单都回传环节、原因和下一步。
详见docs/批量导出与挂单清单.md。
"""
from __future__ import annotations

import argparse
import datetime as dt
import math
from pathlib import Path
import statistics
import sys
import time
import traceback

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from finance_bill_export import (MODES, PROCESSED_RESULT, Cache, explain_failure, export_one, is_processed, merge,  # noqa: E402
                                 money_text, select_bills)
from finance_bill_pending import (PENDING_FILTERS, SCOPES, clean_multi, collect_pending, latest_log,  # noqa: E402
                                  pending_reason, read_contact)
from finance_page_session import BatchError, Bridge, BridgeLost, PageError, ensure_page, release  # noqa: E402
from run_report import BLOCKED, ERROR, RunReport, write_json  # noqa: E402
from simple_xlsx import write_xlsx  # noqa: E402

QUERY_TIMEOUT = 90
CONSECUTIVE_FAILURE_LIMIT = 3
PAGE_SOURCES = ('finance_http.js', 'finance_business_api.js', 'finance_print_api.js', 'finance_bill_batch_api.js')


def default_root():
    # 部署在“资料根\工具\批量导出”时，成品放到同一资料根的“输出”下。
    deployed = HERE.parent.parent / '输出'
    if deployed.is_dir():
        return deployed / '批量导出'
    return HERE.parent / '.local' / 'bill-batch-output'


def page_source():
    return '\n'.join((HERE / name).read_text(encoding='utf-8') for name in PAGE_SOURCES)


def check_account(uid, args):
    # 走统一接口时必须说明本次账号；工具自己开的页也可能登着别人的号。
    expected = getattr(args, 'expected_userid', None)
    if expected and uid != expected:
        raise BatchError('当前登录账号 %s 与要求的 %s 不符，未执行。' % (uid, expected), '核对登录账号', '在Edge切换到正确账号后重跑')


def read_lists(page, uid, queries):
    value = page.call('reimbursementBillBatch', {'action': 'list', 'expected_userid': uid, 'queries': queries}, QUERY_TIMEOUT)
    return value


class Run:
    """一次运行的目录、日志和回传；SSH下用pythonw跑时也能看进度和结果。"""

    def __init__(self, root, label, report=None):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.state = root / '.状态'
        self.state.mkdir(exist_ok=True)
        self.stamp = dt.datetime.now().strftime('%Y%m%d_%H%M%S')
        self.folder = root / ('%s_%s' % (self.stamp, label))
        self.log = self.state / '最近一次运行.log'
        self.log.write_text('', encoding='utf-8')
        self.report = report or RunReport('finance_bill_batch', label, self.state / '最近结果.json')

    def say(self, message):
        line = '[%s] %s' % (dt.datetime.now().strftime('%H:%M:%S'), message)
        with self.log.open('a', encoding='utf-8') as handle:
            handle.write(line + '\n')
        if sys.stdout is not None:
            print(line, flush=True)

    def close(self):
        for line in self.report.lines():
            self.say(line)
        return self.report.result['exit_code']


def percentile(values, q):
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def run_export(args):
    full = args.with_invoices
    label, description = MODES[full]
    run = Run(Path(args.output_root), label, getattr(args, 'report', None))
    report = run.report
    started = time.monotonic()
    bridge = Bridge()
    page, identity, opened = ensure_page(bridge, run.state, args.wait_login, run.say)
    uid = identity['uid']
    try:
        check_account(uid, args)
        page.install(page_source())
        run.say('账号 %s %s；模式：%s。' % (uid, identity.get('uname') or '', description))
        try:
            listing = read_lists(page, uid, [{'scope': 'USER', 'status': ''}])
        except PageError as error:
            raise BatchError('读取报销单列表失败：' + str(error), '读取报销单列表', explain_failure(str(error))[1]) from error
        rows = listing['results'][0]['rows']
        serials = [s.strip() for s in args.serials.split(',') if s.strip()] if args.serials else None
        chosen = select_bills(rows, since=args.since, until=args.until, serials=serials, limit=args.limit)
        waiting = [row for row in chosen if not is_processed(row)]
        run.say('本人全部 %d 单，审批完成且符合条件 %d 单，其中财务已处理 %d 单不打印，待导出 %d 单（列表读取 %.1f 秒）。' % (
            len(rows), len(chosen), len(chosen) - len(waiting), len(waiting), listing['elapsed_ms'] / 1000))
        if args.plan:
            for index, row in enumerate(chosen, 1):
                mark = '  [已处理，不打印]' if is_processed(row) else ''
                run.say('%3d  %s  %s  %s  %s%s' % (index, row['t.serial_no'], row.get('t.req_date'), row.get('t.status_name'), row.get('t.abst'), mark))
            report.finish(summary='预览：待导出%d单，未打印。' % len(waiting), counts={'selected': len(chosen), 'waiting': len(waiting)})
            return run.close()
        if not waiting:
            report.finish(summary='没有待导出的单据。', counts={'selected': len(chosen), 'waiting': 0})
            return run.close()
        cache = Cache(Path(args.output_root), full)
        entries, timings, consecutive = [], [], 0
        for index, row in enumerate(chosen, 1):
            serial, summary = row['t.serial_no'], row.get('t.abst', '')
            entry = {'index': index, 'serial': serial, 'summary': summary, 'amount': row.get('t.total_amt'),
                     'status': row.get('t.status_name'), 'date': row.get('t.req_date'), 'pages': None, 'path': None,
                     'result': '', 'stage': '', 'reason': '', 'next_step': '', 'start_page': None, 'seconds': None}
            entries.append(entry)
            label_item = '%s %s' % (serial, summary[:24])
            if is_processed(row):
                entry.update(result=PROCESSED_RESULT)
                continue
            cached = None if args.refresh else cache.get(row, full)
            if cached:
                entry.update(path=cached['path'], pages=cached['pages'], result='已缓存')
                if not cached.get('serial_seen'):
                    entry.update(reason='首页未读到单号', next_step='打开这一单核对')
                run.say('[%d/%d] %s 已有缓存，跳过学校打印' % (index, len(chosen), serial))
                consecutive = 0
                continue
            began = time.monotonic()
            try:
                outcome = export_one(page, uid, row, full, run.say)
            except PageError as error:
                entry['seconds'] = round(time.monotonic() - began, 2)
                if error.identity_changed:
                    raise BatchError('运行中登录身份变化或会话失效，已停止。', error.stage or '发起打印', '重新登录后重跑，已取得的单不会重打') from error
                # 打印不是财务写入，未知结果不在本次重发；清掉页面标记，下次运行会补这一单。
                try:
                    page.reset_print_state()
                except PageError:
                    pass  # 连接已断时清不了标记，下面照常回传这一单的问题。
                reason, next_step = explain_failure(str(error))
                stage = error.stage or '发起打印'
                original = str(error) + (' ｜ 最后请求：' + error.trace if error.trace else '')
                entry.update(result='未取得', stage=stage, reason=reason, next_step=next_step)
                report.add_problem(stage, reason, next_step, item=label_item, category='未取得', original=original)
                run.say('[%d/%d] %s 未取得（%s）：%s' % (index, len(chosen), serial, stage, reason))
                consecutive += 1
                if consecutive >= CONSECUTIVE_FAILURE_LIMIT:
                    raise BatchError('连续%d单失败，已停止，避免继续占用学校接口。最后一单：%s' % (CONSECUTIVE_FAILURE_LIMIT, reason),
                                     stage, next_step) from error
                continue
            consecutive = 0
            seconds = round(time.monotonic() - began, 2)
            entry['seconds'] = seconds
            if 'processed' in outcome:
                entry.update(result=PROCESSED_RESULT, reason=outcome['processed'])
                run.say('[%d/%d] %s 财务已处理，不打印' % (index, len(chosen), serial))
                continue
            if 'rejected' in outcome:
                next_step = '金额或摘要与学校不一致，核对这一单' if outcome.get('code') == 'input_binding_mismatch' else '按学校提示处理后重跑'
                entry.update(result='学校拒绝打印', stage=outcome['stage'], reason=outcome['rejected'], next_step=next_step)
                report.add_problem(outcome['stage'], outcome['rejected'], next_step, item=label_item, category='学校拒绝', original=outcome['rejected'])
                run.say('[%d/%d] %s 学校拒绝（%s）：%s' % (index, len(chosen), serial, outcome['stage'], outcome['rejected'][:80]))
                continue
            saved = cache.put(row, full, outcome['raw'], outcome['pages'], outcome['serial_seen'])
            entry.update(path=saved['path'], pages=outcome['pages'], result='已导出')
            if not outcome['serial_seen']:
                entry.update(stage='PDF校验', reason='首页未读到单号', next_step='打开这一单核对')
                report.add_problem('PDF校验', '首页未读到单号，已收入合集', '打开这一单核对', item=label_item, category='需抽查')
            timings.append(seconds)
            run.say('[%d/%d] %s %d页 %.1f秒  %s' % (index, len(chosen), serial, outcome['pages'], seconds, summary[:24]))
    finally:
        release(bridge, opened, run.state)
    ready = [e for e in entries if e['path']]
    expected = [e for e in entries if e['result'] != PROCESSED_RESULT]
    run.folder.mkdir(parents=True, exist_ok=True)
    day = dt.date.today().strftime('%Y%m%d')
    merged_name, pages_total, merged_sha = None, 0, None
    if ready:
        complete = len(ready) == len(expected)
        merged_name = '报销单合集_%s_%d单_%s%s.pdf' % (label, len(ready), day, '' if complete else '_部分完成')
        try:
            pages_total, merged_sha = merge(ready, run.folder / merged_name)
        except BatchError as error:
            raise BatchError(str(error), '合并PDF', '逐单文件在“逐单”目录，重跑一次；重复出现发给维护人') from error
    table = [[e['index'], e['serial'], e['summary'], float(money_text(e['amount'])), e['status'], e['date'], e['pages'] or '',
              e['start_page'] or '', e['result'], e['stage'], e['reason'], e['next_step']] for e in entries]
    write_xlsx(run.folder / '导出清单.xlsx', '导出清单', ['序号', '单号', '摘要', '金额', '状态', '申请日期', '页数', '合集起始页', '结果', '问题环节', '原因', '下一步'],
               table, [6, 12, 44, 12, 22, 12, 6, 10, 14, 14, 36, 30], numeric=(3,))
    elapsed = round(time.monotonic() - started, 1)
    fresh = len(timings)
    counts = {'selected': len(entries), 'exported_new': fresh, 'reused_cache': sum(e['result'] == '已缓存' for e in entries),
              'processed_skipped': sum(e['result'] == PROCESSED_RESULT for e in entries),
              'failed': sum(e['result'] in ('未取得', '学校拒绝打印') for e in entries), 'merged_pages': pages_total}
    timing = {'total_seconds': elapsed, 'median_seconds_per_new_bill': statistics.median(timings) if timings else None,
              'p95_seconds_per_new_bill': percentile(timings, 0.95) if timings else None}
    text = '共%d单：新导出%d，缓存%d，已处理未打印%d，有问题%d；合集%d页，用时%.1f秒%s。' % (
        counts['selected'], fresh, counts['reused_cache'], counts['processed_skipped'], counts['failed'], pages_total, elapsed,
        '，新取中位%.1f秒/单' % timing['median_seconds_per_new_bill'] if timings else '')
    documents = [{k: (str(v) if isinstance(v, Path) else v) for k, v in e.items()} for e in entries]
    result = report.finish(summary=text, counts=counts, outputs={'folder': str(run.folder), 'merged_pdf': merged_name, 'merged_sha256': merged_sha},
                           mode=label, account=uid, timing=timing, documents=documents)
    write_json(run.folder / '回执.json', result)
    run.say('成品：' + str(run.folder / (merged_name or '')))
    return run.close()


def run_pending(args):
    scopes = SCOPES[args.scope]
    run = Run(Path(args.output_root), '挂单清单', getattr(args, 'report', None))
    report = run.report
    started = time.monotonic()
    bridge = Bridge()
    page, identity, opened = ensure_page(bridge, run.state, args.wait_login, run.say)
    uid = identity['uid']
    try:
        check_account(uid, args)
        page.install(page_source())
        queries = [{'scope': scope, 'status': status} for scope in scopes for status in PENDING_FILTERS]
        # 空状态的全列表用来兜底“意见写了挂起、状态却不在筛选里”的单。
        queries += [{'scope': scope, 'status': ''} for scope in scopes]
        try:
            listing = read_lists(page, uid, queries)
        except PageError as error:
            raise BatchError('读取挂单列表失败：' + str(error), '读取挂单列表', explain_failure(str(error))[1]) from error
        skipped = [r for r in listing['results'] if r.get('skipped')]
        pending = collect_pending(listing['results'])
        run.say('账号 %s；挂单 %d 单（列表读取 %.1f 秒）。' % (uid, len(pending), listing['elapsed_ms'] / 1000))
        if skipped:
            names = '、'.join(sorted({PENDING_FILTERS.get(r['status'], r['status']) for r in skipped}))
            report.add_problem('读取挂单列表', '本账号没有这些状态选项，未查询：' + names, '一般不用处理；若这类挂单确实存在，发给维护人', category='未查询')
        logs = {}
        if pending:
            try:
                value = page.call('reimbursementBillBatch', {'action': 'checklog', 'expected_userid': uid,
                                  'items': [{'serial': p['row']['t.serial_no'], 'workflow': p['row'].get('t.wf_name') or ''} for p in pending]}, QUERY_TIMEOUT)
            except PageError as error:
                value = {'logs': {}, 'errors': {p['row']['t.serial_no']: str(error) for p in pending}}
            logs = value['logs']
            for serial, message in value['errors'].items():
                report.add_problem('读取审批记录', '审批完成时间没读到，挂单理由不受影响', '需要时到财务系统查看这一单', item=serial, category='字段缺失', original=message)
            for item in pending:
                if '本人' in item['scopes']:
                    item['contact'], problem = read_contact(page, uid, item['row'])
                    if problem:
                        report.add_problem('读取单据备注', '联系人没读到，挂单理由不受影响', '需要时到财务系统查看这一单备注',
                                           item=item['row']['t.serial_no'], category='字段缺失', original=problem)
    finally:
        release(bridge, opened, run.state)
    rows = []
    for index, item in enumerate(pending, 1):
        row = item['row']
        latest = latest_log(logs.get(row['t.serial_no'], []))
        reason = pending_reason(row)
        if not reason:
            report.add_problem('读取挂单理由', '当前列表没有理由正文', '读取本单的“查看报销流转”', item=row['t.serial_no'], category='字段缺失')
        rows.append([index, row['t.serial_no'], item['kinds'][0], row.get('t.status_name'), reason, item.get('contact', ''), row.get('t.abst'),
                     float(money_text(row.get('t.total_amt'))), row.get('t.REQ_INFO'), row.get('t.req_mobile'), clean_multi(row.get('t.banksname')),
                     clean_multi(row.get('t.uni_prj_code')), row.get('t.req_date'), latest.get('t.op_date') or '', '、'.join(item['scopes']), '', ''])
    run.folder.mkdir(parents=True, exist_ok=True)
    name = '挂单清单_%d单_%s.xlsx' % (len(rows), run.stamp)
    write_xlsx(run.folder / name, '挂单清单',
               ['序号', '报销单号', '挂单类型', '当前状态', '挂单理由', '单据备注（联系人）', '摘要', '金额', '报销人', '手机', '收款人', '项目编号', '申请日期',
                '审批完成时间', '范围', '处理进度', '备注'],
               rows, [6, 12, 16, 20, 70, 26, 34, 11, 20, 13, 14, 15, 11, 18, 9, 12, 16], numeric=(7,))
    elapsed = round(time.monotonic() - started, 1)
    result = report.finish(summary='挂单%d单，用时%.1f秒。' % (len(rows), elapsed), counts={'pending': len(rows)},
                           outputs={'folder': str(run.folder), 'excel': name}, account=uid, scopes=scopes, total_seconds=elapsed)
    write_json(run.folder / '回执.json', result)
    run.say('成品：' + str(run.folder / name))
    return run.close()


def build_parser():
    parser = argparse.ArgumentParser(prog='finance_bill_batch', description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)

    def shared(command):
        command.add_argument('--output-root', '--输出', default=str(default_root()), help='成品根目录')
        command.add_argument('--wait-login', '--等待登录', type=int, default=300, help='未登录时等待本人登录的秒数，0表示不等')
        command.add_argument('--expected-userid', '--账号', help='本次财务账号；页面登录的不是它就停止')

    export = commands.add_parser('export', aliases=['导出'], help='批量导出审批后的报销单并合成一个PDF')
    shared(export)
    export.add_argument('--with-invoices', '--含发票', action='store_true', help='连同发票等附件；默认只导出审批单')
    export.add_argument('--since', '--从', help='申请日期起，YYYY-MM-DD')
    export.add_argument('--until', '--到', help='申请日期止，YYYY-MM-DD')
    export.add_argument('--serials', '--单号', help='只导出这些单号，逗号分隔')
    export.add_argument('--limit', '--限量', type=int, help='最多导出多少单')
    export.add_argument('--refresh', '--重新下载', action='store_true', help='忽略缓存重新打印（学校打印次数会增加）')
    export.add_argument('--plan', '--预览', action='store_true', help='只列出将导出的单据，不打印')
    export.set_defaults(handler=run_export)

    pending = commands.add_parser('pending', aliases=['挂单'], help='把挂单信息批量存成Excel')
    shared(pending)
    pending.add_argument('--scope', '--范围', choices=sorted(SCOPES), default='all', help='本人、负责项目或全部，默认全部')
    pending.set_defaults(handler=run_pending)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    state = Path(args.output_root) / '.状态'
    args.report = RunReport('finance_bill_batch', args.command, state / '最近结果.json')

    def stop(status, summary, problem):
        # 登录受阻、程序崩溃也要写结果文件；pythonw没有stderr，不写就是无声退出。
        args.report.add_problem(*problem[:3], original=problem[3] if len(problem) > 3 else '')
        args.report.finish(status, summary=summary)
        state.mkdir(parents=True, exist_ok=True)
        with (state / '最近一次运行.log').open('a', encoding='utf-8') as handle:
            for line in args.report.lines():
                handle.write(line + '\n')
                if sys.stdout is not None:
                    print(line, flush=True)
        return args.report.result['exit_code']

    try:
        return args.handler(args)
    except BatchError as error:
        return stop(BLOCKED, str(error), (error.stage, str(error), error.next_step))
    except BridgeLost as error:
        reason, next_step = explain_failure(str(error))
        return stop(BLOCKED, reason, ('连接Edge', reason, next_step, str(error)))
    except Exception as error:
        return stop(ERROR, '程序异常：%s' % type(error).__name__,
                    ('运行', '程序内部错误', '把最近结果.json发给维护人', traceback.format_exc()[-600:]))


if __name__ == '__main__':
    raise SystemExit(main())
