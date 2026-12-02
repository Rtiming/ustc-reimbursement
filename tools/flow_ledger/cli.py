"""命令行：python3 tools/flow_ledger <命令> [参数]。"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from run_report import RunReport, BLOCKED, COMPLETE, PARTIAL, ERROR, write_json
from decimal import Decimal

from . import api
from . import db as DB
from .store import FlowError


def _print(data, as_json: bool):
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return
    if isinstance(data, dict) and 'level' in data and isinstance(data.get('rows'), list):
        print(f'{data["level"]}：{data["count"]}行  筛选={ {k: v for k, v in data["filters"].items() if v} }')
        keys = (['学校单号', '摘要', '申请人', '申报额', '收款分配', '派生状态', '学校付款日', '到账情况', '要处理']
                if data['level'] == 'claims' else
                ['编号', '说明', '付款人', '金额', '学校单号', '派生状态', '已到账', '流水核对', '要处理'])
        for row in data['rows']:
            print(' | '.join(str(row.get(k, ''))[:40] for k in keys))
        if data.get('report'):
            print('已写：', '、'.join(data['report']['outputs']))
        return
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog='flow_ledger', description='整体个人消费与报销管理：多渠道流水、平台订单、消费分析与全链报销')
    p.add_argument('--profile', help='本机配置（缺省沿AI台账的.local/ai-ledger-profile.json）')
    p.add_argument('--json', action='store_true', help='JSON输出')
    sub = p.add_subparsers(dest='cmd', required=True)

    s = sub.add_parser('init', help='建流水处和config.json')
    s.add_argument('--owner', default='')
    s.add_argument('--apply', action='store_true')

    s = sub.add_parser('accounts', help='从现有台账生成或补全账户清单')
    s.add_argument('--apply', action='store_true')

    s = sub.add_parser('account-add', help='手工登记一个账户（银行明细导入前登记它属于哪个账户）')
    s.add_argument('account_id', help='如ACC-CMB-DEBIT-1234')
    s.add_argument('--kind', required=True, help='借记卡、信用卡、钱包余额等')
    s.add_argument('--institution', required=True)
    s.add_argument('--holder', required=True)
    s.add_argument('--tail4', default='')
    s.add_argument('--aliases', default='', help='历史写法，用“；”分隔')
    s.add_argument('--note', default='')
    s.add_argument('--replace', default='', help='替换掉的旧账户ID（别名并过来）')

    sub.add_parser('parsers', help='列出已登记的账单与订单解析器')

    s = sub.add_parser('parse', help='只解析、不导入，看条数和样例')
    s.add_argument('file')
    s.add_argument('--parser')

    s = sub.add_parser('import', help='导入一份资金账单（默认预览）')
    s.add_argument('file')
    s.add_argument('--parser')
    s.add_argument('--holder', default='', help='账单所属人，缺省为本人')
    s.add_argument('--account', default='', help='整份属于哪个账户（银行明细用）')
    s.add_argument('--via', default='本人发来', help='怎么取得的：手机代理、邮件、本人发来、网页')
    s.add_argument('--source-kind', default='full_statement')
    s.add_argument('--period-basis', default='')
    s.add_argument('--coverage-months', default='', help='用分号分隔YYYY-MM')
    s.add_argument('--allow-check-fail', action='store_true', help='已知摘要行有差异时显式放行落盘')
    s.add_argument('--apply', action='store_true')
    s.add_argument('--take-lock', action='store_true')

    s = sub.add_parser('order-import', help='导入一份平台订单及商品明细（美团/饿了么/京东/淘宝/滴滴/12306，默认预览）')
    s.add_argument('file')
    s.add_argument('--parser')
    s.add_argument('--buyer', default='', help='下单人，缺省为本人')
    s.add_argument('--via', default='平台导出')
    s.add_argument('--apply', action='store_true')
    s.add_argument('--take-lock', action='store_true')

    s = sub.add_parser('eml-extract', help='从EML电子账单邮件提取PDF/CSV/XLSX/ZIP附件并设只读')
    s.add_argument('eml_file')
    s.add_argument('--out', required=True, help='输出目录')

    s = sub.add_parser('unlock', help='解开加密压缩包；解压码从标准输入读一行，不记录')
    s.add_argument('archive')
    s.add_argument('--out', required=True, help='解出到哪个目录')

    s = sub.add_parser('intake', help='收件：从邮件归档取账单、登记手机拉回的原件、整批导入')
    isub = s.add_subparsers(dest='intake_cmd', required=True)
    m = isub.add_parser('mail', help='按主题词从邮件归档取带附件的账单邮件（默认只列出）')
    m.add_argument('--batch', required=True, help='收件批次名，如20261202_首批账单')
    m.add_argument('--since', required=True, help='ISO时间，如2026-12-01T00:00:00Z')
    m.add_argument('--keyword', action='append', help='主题关键词，可重复；缺省用config里的mail_keywords')
    m.add_argument('--apply', action='store_true')
    r = isub.add_parser('register', help='把已放进批次目录的原件登记进清单（只读、记SHA）')
    r.add_argument('--batch', required=True)
    r.add_argument('--via', default='手机下载')
    r.add_argument('files', nargs='+')
    st = isub.add_parser('status', help='刷新批次清单：哪些包已解压、哪些账单已导入、哪些还缺解压码')
    st.add_argument('--batch', required=True)
    st.add_argument('--apply', action='store_true')
    i = isub.add_parser('import', help='整批导入批次里能识别的账单与订单（默认预览）')
    i.add_argument('--batch', required=True)
    i.add_argument('--holder', default='')
    i.add_argument('--apply', action='store_true')

    s = sub.add_parser('refresh', help='归并、分类、消费类目、学校单据、到账、SQLite索引、看板与报销总表')
    s.add_argument('--no-cache', action='store_true')
    s.add_argument('--dry-run', action='store_true')
    s.add_argument('--take-lock', action='store_true')

    s = sub.add_parser('status', help='按人、案件、经费、状态查报销单或费用')
    s.add_argument('--person', default='')
    s.add_argument('--case', default='')
    s.add_argument('--fund', default='')
    s.add_argument('--state', default='')
    s.add_argument('--items', action='store_true', help='看费用明细（缺省看报销单）')
    s.add_argument('--save', default='', help='把筛选结果另存到报告/<名称>/')

    s = sub.add_parser('trace', help='任一编号（流水号、订单号、付款ID、费用ID、票号、学校单号、案件）查整条链')
    s.add_argument('key')

    sub.add_parser('people', help='人员清单：姓名、学工号、学校账号、角色')

    s = sub.add_parser('link-add', help='人工归并：凭证证明某条流水就是台账某笔（refresh不覆盖，默认预览）')
    s.add_argument('flow_id')
    s.add_argument('--to', required=True, help='存放处:类型:编号，如lab:payment:PAY-CLAUDE-20260806')
    s.add_argument('--why', required=True, help='依据：看过的凭证、聊天、台账行')
    s.add_argument('--role', default='支付记录')
    s.add_argument('--replace', action='store_true', help='替换这条流水已有的人工归并')
    s.add_argument('--apply', action='store_true')

    s = sub.add_parser('link-del', help='删一条归并并记入拒绝列表防复生（默认预览）')
    s.add_argument('link_id')
    s.add_argument('--why', default='人工解除归并')
    s.add_argument('--apply', action='store_true')

    s = sub.add_parser('mark', help='人工财务分类：定为个人、报销候选、亲友往来等（refresh不覆盖，默认预览）')
    s.add_argument('flow_ids', nargs='+')
    s.add_argument('--as', dest='cls', default='', help='分类；不给则撤销人工分类、按规则重算')
    s.add_argument('--why', default='', help='依据')
    s.add_argument('--apply', action='store_true')

    s = sub.add_parser('categorize', help='人工消费类目覆写（与财务分类正交，refresh不覆盖，默认预览）')
    s.add_argument('flow_ids', nargs='+')
    s.add_argument('--category', default='', help='一级消费类目；不给则撤销人工类目')
    s.add_argument('--subcategory', default='', help='二级消费类目')
    s.add_argument('--tags', default='', help='标签，分号分隔')
    s.add_argument('--why', default='', help='依据')
    s.add_argument('--apply', action='store_true')

    s = sub.add_parser('crosscheck', help='四源交叉漏报销与重复排查（可选--with-chat只读查归档元数据）')
    s.add_argument('--with-chat', action='store_true', help='附带只读查询归档节点命中元数据（不返回正文）')
    s.add_argument('--min-amount', default='50', help='高信号消费类目触发核查的最小金额（元，默认50）')

    s = sub.add_parser('analyze', help='个人净消费与收支结构分析（可按年份切面或重写报告与看板）')
    s.add_argument('--year', default='', help='年份，如2026；缺省看全部')
    s.add_argument('--with-chat', action='store_true')
    s.add_argument('--write', action='store_true', help='重新写出个人消费分析MD/XLSX与HTML看板')

    s = sub.add_parser('search', help='按关键词、日期、金额与分类搜索流水')
    for flag, dest in [
        ('q', 'q'),
        ('from', 'date_from'),
        ('to', 'date_to'),
        ('category', 'category'),
        ('class', 'classification'),
        ('account', 'account'),
        ('channel', 'channel'),
        ('merchant', 'merchant'),
    ]:
        s.add_argument('--' + flag, dest=dest, default='')
    s.add_argument('--min', dest='min_amount')
    s.add_argument('--max', dest='max_amount')
    s.add_argument('--limit', type=int, default=100)
    s.add_argument('--include-dup', action='store_true')
    sub.add_parser('insights', help='分析消费、预算与报销周期').add_argument('--year', default='')
    s = sub.add_parser('budget', help='预算执行与样例配置')
    s.add_argument('--init-sample', action='store_true')
    s.add_argument('--apply', action='store_true')
    exports = sub.add_parser('export', help='导出复式账本或视图表格').add_subparsers(dest='format', required=True)
    s = exports.add_parser('beancount')
    s.add_argument('--out')
    s.add_argument('--year', default='')
    s = exports.add_parser('csv')
    s.add_argument('view', choices=DB.ALLOWED_VIEWS)
    s.add_argument('--out', required=True)
    s = sub.add_parser('settle-add', help='人工确认到账或核减')
    s.add_argument('serial_no')
    for flag in ('payee', 'received', 'why'):
        s.add_argument('--' + flag, required=True)
    s.add_argument('--expected', default='')
    s.add_argument('--date', default='')
    s.add_argument('--flow-id', default='')
    s.add_argument('--deduction-amount', default='')
    s.add_argument('--deduction', action='store_true', help='确认应收与实收的差额已审核核减')
    s.add_argument('--apply', action='store_true')
    s = sub.add_parser('settle-del', help='撤销人工到账记录')
    s.add_argument('settlement_id')
    s.add_argument('--why', default='人工撤销到账记录')
    s.add_argument('--apply', action='store_true')

    s = sub.add_parser('query', help='只读查询本地派生SQLite白名单视图（不开放任意SQL）')
    s.add_argument('view', choices=DB.QUERYABLE, help='预定义只读视图名')
    s.add_argument('--month', default='', help='月份前缀筛选，如2026-11')
    s.add_argument('--category', default='', help='一级消费类目筛选')
    s.add_argument('--person', default='', help='人员姓名筛选')
    s.add_argument('--limit', type=int, default=200)

    s = sub.add_parser('index', help='构建或增量刷新多维统一倒排索引与凭证图库（.local/search_index.db）')
    s.add_argument('--no-evidence', action='store_true', help='跳过本地凭证文件扫描')
    s.add_argument('--full', action='store_true', help='忽略增量stat缓存全量重算SHA')

    s = sub.add_parser('omni-search', help='跨流水、订单、台账、学校单据与本地凭证文件一键全文检索')
    s.add_argument('query', nargs='?', default='', help='搜索关键词')
    s.add_argument('--type', dest='entity_types', action='append', default=[], help='限定实体类型，可重复')
    s.add_argument('--from', dest='date_from', default='')
    s.add_argument('--to', dest='date_to', default='')
    s.add_argument('--min', dest='min_amount')
    s.add_argument('--max', dest='max_amount')
    s.add_argument('--limit', type=int, default=50)

    s = sub.add_parser('graph', help='按任意编号（票号/单号/流水号/订单号/SHA前缀）做多跳关系图反查')
    s.add_argument('ref_key')
    s.add_argument('--depth', type=int, default=2)

    s = sub.add_parser('evidence-audit', help='审计重复SHA凭证、疑似孤立未登发票与断链路径')
    s.add_argument('--limit', type=int, default=100)

    s = sub.add_parser('dropzone', help='扫描待导入目录：自动识别已导入、加密包、EML、可用账单与未知表头')
    s.add_argument('drop_dir')
    s.add_argument('--apply', action='store_true', help='导入已识别账单，列出待处理原件')

    s = sub.add_parser('sniff', help='自动嗅探未知CSV/JSON表格表头并生成草稿解析配置')
    s.add_argument('file')

    s = sub.add_parser('fetch-plan', help='按账户月度覆盖缺口生成本月账单补拉计划')
    s.add_argument('--as-of', default='')

    s = sub.add_parser('suggest-rules', help='零回归消费分类规则挖掘提案（默认只预览，--apply写入taxonomy.local.json）')
    s.add_argument('--min-count', type=int, default=2)
    s.add_argument('--min-total', default='50')
    s.add_argument('--max', dest='max_proposals', type=int, default=30)
    s.add_argument('--apply', action='store_true')

    s = sub.add_parser('audit', help='四维深度对账与财务健康评分（余额连续性、覆盖断档、报销闭环率、成员往来）')
    s.add_argument('--json', action='store_true', default=argparse.SUPPRESS, help='JSON输出')
    s.add_argument('--as-of', default='')

    s = sub.add_parser('digest', help='生成月度个人消费与报销巡检简报')
    s.add_argument('--month', default='', help='月份YYYY-MM；省略自动选最新完整月')
    s.add_argument('--write', action='store_true', help='写出到记账/报告/月度简报_<YYYY-MM>.md')

    s = sub.add_parser('pipeline', help='端到端巡检：邮件/收件检查 → 刷新 → 跨源核查 → 审计/索引 → 自检 → 行动清单')
    s.add_argument('--batch', default='', help='收件批次名')
    s.add_argument('--since', default='', help='邮件检索起始ISO时间')
    s.add_argument('--with-chat', action='store_true')
    s.add_argument('--with-index', action='store_true', help='同步增量刷新多维凭证统一索引库')
    s.add_argument('--min-amount', default='50')
    s.add_argument('--apply', action='store_true')
    s.add_argument('--take-lock', action='store_true')

    s = sub.add_parser('check', help='自检（引用、循环、退款守恒、隐私、原件与可选SHA-256复核）')
    s.add_argument('--verify-sha', action='store_true', help='逐份重算并核对原件SHA-256')
    for name in ('coverage', 'ai-reconcile', 'school-inflows', 'reclassify'):
        sub.add_parser(name)
    for name in ('refresh', 'analyze', 'insights', 'digest', 'pipeline', 'coverage', 'ai-reconcile'):
        sub.choices[name].add_argument('--as-of', metavar='YYYY-MM-DD')
    s = sub.add_parser('fetch-cycle', help='登记账户月度取数阶段')
    for key in ('month', 'account', 'channel', 'stage'):
        s.add_argument('--' + key, required=True)
    s.add_argument('--owner-interventions', type=int)
    s.add_argument('--intervention-reasons', action='append')
    s.add_argument('--source-ids', action='append')
    s.add_argument('--note')
    s.add_argument('--apply', action='store_true')
    s = sub.add_parser('activity-migrate', help='预览或写入活动台账')
    s.add_argument('--target', required=True)
    inputs = s.add_mutually_exclusive_group(required=True)
    inputs.add_argument('--spec')
    inputs.add_argument('--init-only', action='store_true')
    s.add_argument('--apply', action='store_true')
    return p


def _import_dropzone(ctx, result):
    result['files'] = []
    result['unrecognized'] = []
    for group, default_reason in [('encrypted_zip', '请先解压'), ('eml_files', '请先提取附件'),
                                  ('unknown_files', '格式待核对')]:
        for entry in result[group]:
            result['unrecognized'].append({'file': entry['path'], 'reason': entry.get('reason') or default_reason})
    for entry in result['ready_to_import']:
        if entry.get('duplicate_of'):
            continue
        importer = api.import_order_file if entry['entity_kind'] == 'order' else api.import_file
        try:
            result['files'].append(importer(ctx, entry['path'], parser=entry['parser_name'], apply=True))
        except FlowError as exc:
            result['unrecognized'].append({'file': entry['path'], 'reason': str(exc)})


def _report_for(args):
    action = args.cmd if args.cmd != 'intake' else 'intake-' + args.intake_cmd
    real = (action == 'index' or (action == 'refresh' and not args.dry_run)
            or (action == 'digest' and args.write)
            or (action in {'pipeline', 'intake-import', 'dropzone', 'import', 'order-import', 'activity-migrate'}
                and args.apply))
    if real:
        folder = Path(os.environ.get('FLOW_RUN_REPORT_DIR') or api.store.REPO / '.local/run-reports')
        return RunReport('flow', action, folder / ('flow-' + action + '.json'))
    if action in {'pipeline', 'audit'}:
        return RunReport('flow', action, None)


def _finish_run(report, args, out, exc=None):
    action = report.action
    status = out.get('status') if action == 'pipeline' else COMPLETE
    item = getattr(args, 'batch', '') or getattr(args, 'file', '') or getattr(args, 'target', '') or action
    for problem in out.get('problems', []):
        report.add_problem(**problem)
    for row in out.get('unrecognized', []):
        report.add_problem(action, row['reason'], '核对原件格式和解析配置后重试',
                           item=row['file'], original=row['reason'])
    check = out.get('steps', {}).get('check', out.get('check', {}))
    if check.get('ok') is False and not any(p['stage'] == 'check' for p in report.problems):
        for reason in check.get('errors') or ['自检失败']:
            report.add_problem('check', reason, '按自检错误核对来源和引用', item=item, original=reason)
    if exc is not None:
        status = BLOCKED if isinstance(exc, FlowError) else ERROR
        if isinstance(exc, api.GenerationCheckError):
            action = 'check'
        report.add_problem(action, str(exc), '核对来源、参数及已有回执后接续', item=item, original=str(exc))
    elif report.problems and status in (None, COMPLETE):
        status = PARTIAL if out.get('files') or out.get('steps') or out.get('already_imported') else BLOCKED
    value = report.finish(status, executed=report.latest_path is not None, summary=f'{action}，共{len(report.problems)}项问题',
                          counts={'problems': len(report.problems)},
                          outputs={'receipt': out['receipt']} if out.get('receipt') else {})
    if report.latest_path is not None:
        write_json(report.latest_path.with_name('最近结果.json'), value)
    _print(dict(out, run_report=value), args.json)
    return value['exit_code']


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    report = _report_for(args)
    try:
        if args.profile and not Path(args.profile).is_file():
            raise FlowError(f'指定的台账配置不存在：{args.profile}')
        if args.cmd in ('parse', 'parsers') and not (args.profile or os.getenv('FLOW_LEDGER_PROFILE')
                or os.getenv('AI_LEDGER_PROFILE') or (api.store.REPO / '.local/ai-ledger-profile.json').is_file()):
            ctx = {'home': api.store.REPO / 'data/flow_parsers'}
        else:
            ctx = api.context(args.profile)
        if args.cmd == 'coverage':
            out = api.coverage_report(ctx, as_of=args.as_of)
        elif args.cmd == 'ai-reconcile':
            out = api.ai_reconcile_preview(ctx, as_of=args.as_of)
        elif args.cmd == 'reclassify':
            out = api.reclassify_preview(ctx)
        elif args.cmd == 'school-inflows':
            out = api.school_inflows_report(ctx)
        elif args.cmd == 'fetch-cycle':
            out = api.fetch_cycle_update(ctx, args.month, args.account, args.channel, args.stage,
                                         owner_interventions=args.owner_interventions,
                                         intervention_reasons=args.intervention_reasons,
                                         source_ids=args.source_ids, note=args.note, apply=args.apply)
        elif args.cmd == 'activity-migrate':
            out = api.activity_migrate(ctx, args.spec, args.target, init_only=args.init_only, apply=args.apply)
        elif args.cmd == 'init':
            out = api.init(ctx, args.owner, args.apply)
        elif args.cmd == 'accounts':
            out = api.build_accounts(ctx, args.apply)
        elif args.cmd == 'account-add':
            out = api.add_account(ctx, args.account_id, kind=args.kind, institution=args.institution,
                                  holder=args.holder, tail4=args.tail4, aliases=args.aliases, note=args.note,
                                  replace=args.replace)
        elif args.cmd == 'parsers':
            out = api.list_parsers(ctx)
        elif args.cmd == 'parse':
            out = api.parse_preview(ctx, args.file, args.parser)
        elif args.cmd == 'import':
            out = api.import_file(ctx, args.file, parser=args.parser, holder=args.holder, account=args.account,
                                  via=args.via, apply=args.apply, take_lock=args.take_lock,
                                  allow_check_fail=args.allow_check_fail, source_kind=args.source_kind,
                                  period_basis=args.period_basis, coverage_months=args.coverage_months)
        elif args.cmd == 'order-import':
            out = api.import_order_file(ctx, args.file, parser=args.parser, buyer=args.buyer,
                                        via=args.via, apply=args.apply, take_lock=args.take_lock)
        elif args.cmd == 'eml-extract':
            out = api.extract_eml(ctx, args.eml_file, args.out)
        elif args.cmd == 'unlock':
            password = sys.stdin.readline().strip() if not sys.stdin.isatty() else getpass.getpass('解压码：')
            out = api.unlock_archive(ctx, args.archive, args.out, password)
        elif args.cmd == 'intake':
            if args.intake_cmd == 'mail':
                out = api.intake_mail(ctx, args.batch, args.since, args.keyword, args.apply)
            elif args.intake_cmd == 'status':
                out = api.intake_status(ctx, args.batch, apply=args.apply)
            elif args.intake_cmd == 'register':
                out = api.intake_register(ctx, args.batch, args.files, args.via)
            else:
                out = api.intake_import(ctx, args.batch, args.holder, args.apply)
        elif args.cmd == 'refresh':
            out = api.refresh(ctx, args.dry_run, args.take_lock, no_cache=args.no_cache, as_of=args.as_of)
        elif args.cmd == 'status':
            out = api.status(ctx, person=args.person, case=args.case, fund=args.fund, state_name=args.state,
                             level='items' if args.items else 'claims', save=args.save)
        elif args.cmd == 'trace':
            out = api.trace(ctx, args.key)
        elif args.cmd == 'people':
            out = api.people(ctx)
        elif args.cmd == 'link-add':
            out = api.link_add(ctx, args.flow_id, args.to, args.why, role=args.role, replace=args.replace,
                               apply=args.apply)
        elif args.cmd == 'link-del':
            out = api.link_remove(ctx, args.link_id, why=args.why, apply=args.apply)
        elif args.cmd == 'mark':
            out = api.mark(ctx, args.flow_ids, args.cls, args.why, apply=args.apply)
        elif args.cmd == 'categorize':
            out = api.categorize(ctx, args.flow_ids, args.category, args.subcategory, args.why,
                                 tags=args.tags, apply=args.apply)
        elif args.cmd == 'crosscheck':
            out = api.crosscheck(ctx, with_chat=args.with_chat, min_amount=Decimal(args.min_amount))
        elif args.cmd == 'analyze':
            out = api.analyze(ctx, year=args.year, with_chat=args.with_chat, write=args.write, as_of=args.as_of)
        elif args.cmd == 'search':
            out = api.search(ctx, **{k: v for k, v in vars(args).items() if k not in ('cmd', 'json', 'profile')})
        elif args.cmd == 'budget':
            out = api.budget(ctx, init_sample=args.init_sample, apply=args.apply)
        elif args.cmd == 'insights':
            out = api.insights(ctx, args.year, as_of=args.as_of)
        elif args.cmd == 'export':
            out = (
                api.export_beancount(ctx, out_path=args.out, year=args.year)
                if args.format == 'beancount'
                else api.export_csv(ctx, args.view, args.out)
            )
        elif args.cmd == 'settle-add':
            out = api.settle_add(
                ctx,
                args.serial_no,
                args.payee,
                args.received,
                args.why,
                expected_amount=args.expected, flow_id=args.flow_id, deduction_amount=args.deduction_amount,
                received_at=args.date,
                status='审核核减' if args.deduction else '人工确认到账',
                apply=args.apply,
            )
        elif args.cmd == 'settle-del':
            out = api.settle_remove(ctx,args.settlement_id,why=args.why,apply=args.apply)
        elif args.cmd == 'query':
            out = api.query_view(ctx, args.view, month=args.month, category=args.category,
                                 person=args.person, limit=args.limit)
        elif args.cmd == 'index':
            out = api.build_index(ctx, scan_evidence=not args.no_evidence, incremental=not args.full)
        elif args.cmd == 'omni-search':
            out = api.omni_search(
                ctx, args.query, entity_types=tuple(args.entity_types or ()),
                date_from=args.date_from, date_to=args.date_to,
                min_amount=Decimal(args.min_amount) if args.min_amount else None,
                max_amount=Decimal(args.max_amount) if args.max_amount else None,
                limit=args.limit,
            )
        elif args.cmd == 'graph':
            out = api.find_by_ref(ctx, args.ref_key, max_depth=args.depth)
        elif args.cmd == 'evidence-audit':
            out = api.audit_evidence_gaps(ctx, limit=args.limit)
        elif args.cmd == 'dropzone':
            out = api.scan_dropzone(ctx, args.drop_dir)
            if args.apply:
                _import_dropzone(ctx, out)
        elif args.cmd == 'sniff':
            out = api.sniff_table(ctx, args.file)
        elif args.cmd == 'fetch-plan':
            out = api.fetch_plan(ctx, as_of=args.as_of)
        elif args.cmd == 'suggest-rules':
            out = api.suggest_rules(
                ctx, min_count=args.min_count, min_total=Decimal(args.min_total),
                max_proposals=args.max_proposals, apply=args.apply,
            )
        elif args.cmd == 'audit':
            out = api.reconcile_audit(ctx, as_of=args.as_of)
        elif args.cmd == 'digest':
            out = api.monthly_digest(ctx, month=args.month, write=args.write, as_of=args.as_of)
        elif args.cmd == 'pipeline':
            out = api.pipeline(ctx, batch=args.batch, since=args.since, with_chat=args.with_chat,
                               with_index=args.with_index, min_amount=Decimal(args.min_amount),
                               apply=args.apply, take_lock=args.take_lock, as_of=args.as_of)
        else:
            out = api.check(ctx, verify_sha=args.verify_sha)
        if report:
            return _finish_run(report, args, out)
    except Exception as exc:
        if report:
            return _finish_run(report, args, {}, exc)
        if not isinstance(exc, FlowError):
            raise
        print(f'错误：{exc}', file=sys.stderr)
        return 2
    _print(out, args.json)
    if args.cmd == 'check' and not out.get('ok'):
        return 1
    return 0
