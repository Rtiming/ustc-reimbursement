#!/usr/bin/env python3
"""助手项目入口。batch用明确参数接续正式批次；call保留同一接口的JSON调用。"""
import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT/'tools'))
from assistant_api import APIError as APIError, AssistantService
from assistant_contract import dispatch_request, WORKFLOW_PHASES, CASE_PROFILES
from run_report import format_lines
from workflow_report import reported


def batch_index_path(value):
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError('batch-index须为正式索引的本机绝对路径')
    return path


def batch_sequences(value):
    parts = [part.strip() for part in value.split(',')]
    if not parts or any(not part.isascii() or not part.isdecimal() or int(part) < 1 for part in parts):
        raise argparse.ArgumentTypeError('sequences使用逗号分隔的正整数，如4,5')
    sequences = [int(part) for part in parts]
    if len(set(sequences)) != len(sequences):
        raise argparse.ArgumentTypeError('sequences不能重复，避免重复安排同一单据')
    return sequences


def legacy_readback(value):
    parts = value.split(':')
    if len(parts) != 3 or any(not part for part in parts):
        raise argparse.ArgumentTypeError('legacy-readback使用CASE:JOB:ARTIFACT')
    return dict(zip(('case_id', 'job_id', 'artifact_id'), parts))


def grouping_depth(value):
    if value == 'none':
        return None
    if not value.isascii() or not value.isdecimal() or not 0 <= int(value) <= 20:
        raise argparse.ArgumentTypeError('group-strip-dirs使用0至20或none（暂不分组）')
    return int(value)


def wait_for_job(service, request, first, seconds, *, poll=2.0, sleep=None, clock=None):
    """enqueue返回job_id后轮询result直到结束；超时只报告当前状态，不重放、不取消原任务。"""
    import time
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    if (not isinstance(request, dict) or request.get('method') != 'enqueue' or not isinstance(first, dict)
            or not first.get('job_id') or seconds is None or seconds <= 0):
        return first
    query = {'method': 'result', 'params': {'case_id': request['params']['case_id'], 'job_id': first['job_id']}}
    deadline = clock() + seconds
    current = first
    while True:
        current = dispatch_request(service, query)
        if not isinstance(current, dict) or current.get('status') not in ('queued', 'running'):
            return current
        if clock() >= deadline:
            return {**current, 'wait_timed_out': True,
                    'next': '任务仍在进行；稍后用result查询同一job_id，不要重新enqueue'}
        sleep(poll)


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--browser-backend', choices=['edge_applescript','edge_native_messaging'],
                    help='显式选择浏览器通道；失败或超时不自动回退')
    ap.add_argument('--tab-namespace', help='Mac后台通道当前inventory给出的完整标签命名空间')
    ap.add_argument('--window-id', help='与当前后台标签同次inventory核实的窗口ID')
    ap.add_argument('--native-only-isolation', action='store_true',
                    help='原生通道自洽隔离：不用AppleEvent证明旧标签已关闭，只绑定本次原生标签并记录AE关闭状态不可证')
    ap.add_argument('--bind-live', action='store_true',
                    help='Mac原生桥：按本次inventory自动取命名空间，按请求tab_id定位窗口（等同手写--tab-namespace/--window-id）')
    ap.add_argument('--legacy-ae-tab-proof', action='store_true',
                    help='仅Mac后台通道遗留外案隔离：额外读取原AppleEvent完整标签属性，不切换业务通道')
    sub = ap.add_subparsers(dest='command', required=True)
    bridge = sub.add_parser('bridge', help='本机原生扩展准备、安装预览与只读诊断')
    bridge.add_argument('action', choices=['prepare','install','status','inventory','diagnose',
                                          'finalize-normal-launcher','recover','tab-close','ping','reopen','update','new-window','relocate-frozen','installation-result'])
    bridge.add_argument('--execute', action='store_true', help='prepare/install实际执行；默认先预览')
    bridge.add_argument('--request-id', help='Windows交互安装的稳定请求标识')
    bridge.add_argument('--expected-registration-sha256', help='Windows安装预览返回的本机登记SHA')
    bridge.add_argument('--channel', choices=['stable','beta','dev','canary'], default='stable')
    bridge.add_argument('--python', type=batch_index_path, help='本机绝对Python解释器；不安装或下载运行时')
    bridge.add_argument('--phase', choices=['check','auto','sweep','verify'],
                        help='recover：check只读诊断；auto受控停止等待并重建连接；verify验收队列真的在执行')
    bridge.add_argument('--output', type=batch_index_path, help='recover回执的绝对路径')
    bridge.add_argument('--tab-id', help='recover auto/verify用本次inventory的数字标签')
    bridge.add_argument('--window-id', help='recover auto/verify用同次inventory的窗口ID')
    bridge.add_argument('--reason', help='recover auto写入恢复意图的原因说明')
    bridge.add_argument('--installed-review',type=batch_index_path,help='update专用：已核旧安装源码差异的冻结SHA回执')
    access = sub.add_parser('access', help='本机财务会话盘点和静默整理')
    access.add_argument('action', choices=['sessions','portal'])
    access.add_argument('--tidy', action='store_true')
    access.add_argument('--case-id')
    access.add_argument('--expected-userid')
    access.add_argument('--output', type=batch_index_path)
    access.add_argument('--entry', help='门户契约登记的中文入口名称')
    access.add_argument('--tab-id', help='当前已登记门户标签')
    access.add_argument('--execute', action='store_true', help='静默导航；省略时只检查入口契约')
    access.set_defaults(request_id=None)
    contacts = sub.add_parser('contacts', help='按原纸复核准备新联系人版本，或串行仅修正已登记草稿备注')
    contacts.add_argument('--phase', choices=['prepare','preview','run'], default='preview')
    contacts.add_argument('--batch-index', type=batch_index_path, required=True)
    contacts.add_argument('--manifest', type=batch_index_path)
    contacts.add_argument('--contact-review', type=batch_index_path, action='append')
    contacts.add_argument('--output-dir', type=batch_index_path)
    contacts.add_argument('--library-root', type=batch_index_path)
    contacts.add_argument('--profile-id')
    contacts.add_argument('--as-of')
    contacts.add_argument('--sequences', type=batch_sequences)
    contacts.add_argument('--tab-id')
    contacts.add_argument('--expected-userid')
    contacts.add_argument('--execute', action='store_true')
    contacts.add_argument('--material-root', action='append')
    confirmation = sub.add_parser('confirmation-read', help='只读Excel黄色确认栏，校验冻结来源，生成待复核答案')
    confirmation.add_argument('--workbook', type=batch_index_path, required=True)
    confirmation.add_argument('--manifest', type=batch_index_path, required=True)
    confirmation.add_argument('--output', type=batch_index_path, required=True)
    review = sub.add_parser('material-review', help='反馈工作台：查找、启动、补件、复核与导出')
    from material_review_cli import configure as configure_review
    configure_review(review)
    s = sub.add_parser('setup', help='配置项目专用MCP环境及客户端片段，不改助手全局配置')
    s.add_argument('--check-only', action='store_true')
    s.add_argument('--with-materials', action='store_true', help='同时配置锁定的PDF和图片材料依赖，不下载OCR模型')
    s.add_argument('--with-ocr', action='store_true', help='显式安装并启用本机OCR模型；默认不启用')
    s.add_argument('--material-root', action='append', help='MCP可读取的本机材料目录，可重复；不搬移案件或登录状态')
    c = sub.add_parser('call', help='标准JSON请求：method和params；stdout仅JSON结果')
    c.add_argument('--input', type=Path, required=True, help='UTF-8请求文件，或用 - 从标准输入读取')
    c.add_argument('--material-root', action='append')
    c.add_argument('--wait', type=float, metavar='SECONDS',
                   help='enqueue后等待任务结束再输出result（最多SECONDS秒）；只轮询result，不重放任务')
    remote_call = sub.add_parser('remote', help='从当前设备调用已登记的Windows或Mac报销工具')
    remote_call.add_argument('target', choices=['windows', 'mac'])
    remote_call.add_argument('--input', type=Path, help='正式JSON请求文件，- 表示标准输入；省略时查询财务能力')
    remote_call.add_argument('--timeout', type=int, help='本次等待回执的最大秒数，默认随业务运行')
    remote_call.add_argument('--windows-receiver', action='store_true', help=argparse.SUPPRESS)
    flow = sub.add_parser('flow', add_help=False, help='个人消费与报销流水账本')
    flow.add_argument('rest', nargs=argparse.REMAINDER)
    bills = sub.add_parser('bills', add_help=False, help='按账号批量导出审批单（export）或把挂单存Excel（pending），参数同finance_bill_batch')
    bills.add_argument('rest', nargs=argparse.REMAINDER)
    if (Path(__file__).resolve().parent/'tools/remote_update.py').is_file():
        # 维护者设备更新工具不随公开包分发；源码中存在时才提供该子命令。
        remote = sub.add_parser('remote-update', add_help=False, help='把工具更新到已登记的其他电脑：status、push、rollback')
        remote.add_argument('rest', nargs=argparse.REMAINDER)
    b = sub.add_parser('batch', help='按注册专项和正式批次索引接续；默认仅状态，不需手写请求JSON')
    b.add_argument('--scenario', required=True, help='规范库已登记的profile_id；不提供默认专项')
    b.add_argument('--batch-index', required=True, type=batch_index_path, help='正式工具生成的索引绝对路径')
    b.add_argument('--phase', choices=['status', 'run', 'recover', 'verify'], default='status',
                   help='status只查状态；run接续办理；recover恢复原请求；verify只读核验已有草稿并派生本地完成证据')
    b.add_argument('--sequences', type=batch_sequences, help='仅处理指定整理序号，如4,5；省略时由正式索引确定范围')
    b.add_argument('--tab-id', help='执行时明确的当前财务标签，不从旧任务猜测')
    b.add_argument('--expected-userid', help='本批确认的当前登录工号，不继承旧案人员')
    b.add_argument('--execute', action='store_true',
                   help='仅run/recover/verify接受；省略时不访问浏览器，recover/verify执行也不重放写入')
    b.add_argument('--allow-incomplete', action='store_true',
                   help='仅来源及基本信息/经费已核而收款未知的案先办funding/basic；仍不放行付款、审核或提交')
    b.add_argument('--material-root', action='append', help='本次可访问的本机材料目录，可重复')
    w = sub.add_parser('workflow', help='逐案接续、确认已保存的超时恢复及清单交付；不需改代码或请求文件')
    w.add_argument('--case-id', help='已登记批次入口；自动读取本案指针、登录人、工作窗和准备授权')
    w.add_argument('--scenario')
    w.add_argument('--batch-index', type=batch_index_path)
    w.add_argument('--phase', choices=WORKFLOW_PHASES, default=None)
    w.add_argument('--submission-authorization', type=batch_index_path, help='批量提交授权JSON，绑定本批SHA、账号、单号及本人同意')
    w.add_argument('--sequences', type=batch_sequences)
    w.add_argument('--tab-id')
    w.add_argument('--expected-userid')
    w.add_argument('--execute', action='store_true')
    w.add_argument('--merge-pdf', action=argparse.BooleanOptionalAction, default=None, help='print阶段：是否将逐单PDF合并')
    w.add_argument('--finance-only', action=argparse.BooleanOptionalAction, default=None, help='print阶段：是否仅打印财务信息，不含附件')
    w.add_argument('--allow-incomplete', action='store_true')
    w.add_argument('--delivery-plan', type=batch_index_path)
    w.add_argument('--output-root', type=batch_index_path)
    w.add_argument('--legacy-readback', type=legacy_readback, action='append', default=[])
    w.add_argument('--render-excel', action='store_true')
    w.add_argument('--final-delivery', action='store_true', help='只在全部原任务已核清时结束交付快照；仍有pending会拒绝')
    w.add_argument('--node', type=batch_index_path, help='本机受信任Node运行时；与module-root成对')
    w.add_argument('--module-root', type=batch_index_path, help='本机受信任node_modules目录')
    w.add_argument('--material-root', action='append')
    w.add_argument('--full-output', action='store_true', help='执行后的stdout包含完整报告；缺省只给状态、计数与已落盘报告路径')
    m = sub.add_parser('materials', help='来源、分组与输出用参数给定；复用正式材料归档/识别候选入口')
    m.add_argument('--case-id', required=True)
    m.add_argument('--source', type=batch_index_path, action='append', required=True)
    m.add_argument('--output-dir', type=batch_index_path, required=True)
    m.add_argument('--group-strip-dirs', type=grouping_depth, required=True)
    m.add_argument('--case-profile', choices=CASE_PROFILES, default='student_activity')
    m.add_argument('--field-review', type=batch_index_path)
    m.add_argument('--wait-seconds', type=float, default=300)
    m.add_argument('--execute', action='store_true')
    m.add_argument('--create-case', action='store_true')
    m.add_argument('--material-root', action='append')
    # REMAINDER遇到首个以短横开头的参数会先触发外层解析，先确定子命令再透传。
    if sys.argv[1:2] == ['flow']:
        args = ap.parse_args(['flow'])
        args.rest = sys.argv[2:]
    else:
        args = ap.parse_args()
    if args.command == 'flow':
        from flow_ledger.cli import main as flow_main

        return flow_main(args.rest)
    if args.command == 'remote':
        from remote_call import call_remote, read_request
        request = read_request(args.input) if args.input else {'method': 'capabilities', 'params': {'intent': 'finance'}}
        result, code = call_remote(ROOT / '.local' / 'remote-targets.json', args.target, request,
                                   args.timeout, windows_receiver=args.windows_receiver,
                                   browser_binding=({'backend': args.browser_backend,
                                                     'tab_namespace': args.tab_namespace,
                                                     'window_id': args.window_id}
                                                    if any((args.browser_backend, args.tab_namespace, args.window_id))
                                                    else None))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return code
    if getattr(args, 'native_only_isolation', False):
        os.environ['REIMBURSEMENT_NATIVE_ONLY_ISOLATION'] = '1'
    if args.bind_live and (args.tab_namespace or args.window_id or args.browser_backend not in (None, 'edge_native_messaging')):
        ap.error('--bind-live自动取命名空间与窗口，不再手写--tab-namespace/--window-id或选其他通道')
    if args.bind_live and (args.command != 'call' or sys.platform != 'darwin'):
        ap.error('--bind-live只用于Mac上的call请求')
    if args.browser_backend:
        os.environ['REIMBURSEMENT_EDGE_BACKEND'] = args.browser_backend
    if args.tab_namespace:
        os.environ['REIMBURSEMENT_EDGE_TAB_NAMESPACE'] = args.tab_namespace
    if args.window_id:
        os.environ['REIMBURSEMENT_EDGE_WINDOW_ID'] = args.window_id
    if args.legacy_ae_tab_proof:
        os.environ['REIMBURSEMENT_LEGACY_AE_INVENTORY_PROOF'] = '1'
    if args.command == 'access':
        from finance_account import run_cli
        args.workspace = AssistantService().root
        return run_cli(args, ap)
    if args.command == 'bills':
        from finance_bill_batch import main as bills_main
        return bills_main(args.rest)
    if args.command == 'remote-update':
        from remote_update import main as update_main
        return update_main(args.rest)
    if args.command == 'batch' and args.phase == 'status' and args.execute:
        ap.error('status不接受--execute；明确执行须选择run、recover或verify')
    if args.command == 'workflow':
        if args.phase is None:args.phase='ready' if args.case_id and args.execute else 'status'
        if args.case_id:
            if args.scenario or args.batch_index or args.tab_id or args.expected_userid or args.submission_authorization:
                ap.error('登记批次入口从本案配置读取身份与资料，不混入手写运行参数')
        elif not args.scenario or not args.batch_index:ap.error('给--case-id，或明确scenario与batch-index')
        if (args.merge_pdf is not None or args.finance_only is not None) and (not args.case_id or args.phase != 'print'):
            ap.error('两个打印开关仅用于workflow --case-id ... --phase print')
        if args.phase == 'print' and not args.case_id:
            ap.error('print须使用已登记case-id')
        if args.phase == 'status' and args.execute:
            ap.error('status不接受--execute')
        if bool(args.node) != bool(args.module_root):
            ap.error('node与module-root须成对给出')
        if not args.case_id and args.phase in ('submit','prepare-submit') and not args.submission_authorization:
            ap.error('submit须给--submission-authorization，绑定本批及当前账号的明确授权')
    if args.command == 'setup':
        from setup_reimbursement_mcp import setup
        r = setup(args.check_only, with_materials=args.with_materials, material_roots=args.material_root, with_ocr=args.with_ocr)
    elif args.command == 'bridge':
        from assistant_bridge_cli import run as run_bridge
        r = run_bridge(args, ap)
    elif args.command == 'material-review':
        from material_review_cli import run as run_review
        r = run_review(args)
    elif args.command == 'confirmation-read':
        from confirmation_workbook import read_answers
        r = read_answers(args.workbook, args.manifest, args.output)
    elif args.command == 'contacts':
        service = AssistantService(material_roots=args.material_root)
        if args.phase == 'prepare':
            if args.execute or args.manifest or args.sequences or args.tab_id or args.expected_userid:
                ap.error('prepare不接执行/现场参数；只生成新材料版本')
            if not all([args.contact_review,args.output_dir,args.library_root,args.profile_id,args.as_of]):
                ap.error('prepare须给contact-review、output-dir、library-root、profile-id及as-of')
            from contact_amendment_prepare import prepare_contact_amendment
            r = prepare_contact_amendment(service,batch_index=args.batch_index,
                contact_reviews=args.contact_review,output_dir=args.output_dir,
                library_root=args.library_root,profile_id=args.profile_id,as_of=args.as_of)
        else:
            if not args.manifest or any([args.contact_review,args.output_dir,args.library_root,args.profile_id,args.as_of]):
                ap.error('preview/run须给manifest，准备参数只用于prepare')
            if args.phase == 'preview' and args.execute:
                ap.error('preview不接受execute')
            from contact_amendment_run import run_amendments
            r = reported('contacts', args.phase, args.execute, getattr(service,'root',None), lambda: run_amendments(service,args.manifest,args.batch_index,args.sequences,
                args.tab_id,args.expected_userid,args.execute))
    elif args.command == 'materials':
        from materials_workflow import run_materials
        service = AssistantService(material_roots=args.material_root)
        r = reported('materials', 'intake', args.execute, getattr(service,'root',None), lambda: run_materials(service,
            case_id=args.case_id, source_paths=[str(path) for path in args.source],
            output_dir=str(args.output_dir), group_strip_dirs=args.group_strip_dirs,
            execute=args.execute, create_case=args.create_case, case_profile=args.case_profile,
            field_review=str(args.field_review) if args.field_review else None, wait_seconds=args.wait_seconds))
    elif args.command == 'workflow':
        if args.case_id:
            from registered_workflow import run_registered_workflow
            service=AssistantService(material_roots=args.material_root)
            r=reported('workflow',args.phase,args.execute,getattr(service,'root',None),lambda:run_registered_workflow(service,case_id=args.case_id,phase=args.phase,execute=args.execute,
                print_options=({'merge_pdf':args.merge_pdf,'finance_only':args.finance_only,'output_root':str(args.output_root) if args.output_root else None,'sequences':args.sequences} if args.phase=='print' else None),
                progress=lambda event:print(json.dumps(event,ensure_ascii=False),file=sys.stderr,flush=True)))
        else:
            from reimbursement_workflow import run_workflow
            runtime = {'node': str(args.node), 'module_root': str(args.module_root)} if args.node else None
            service = AssistantService(material_roots=args.material_root)
            r = reported('workflow', args.phase, args.execute, getattr(service,'root',None), lambda: run_workflow(service,
            scenario=args.scenario, batch_index=str(args.batch_index), phase=args.phase,
            sequences=args.sequences, tab_id=args.tab_id, expected_userid=args.expected_userid,
            execute=args.execute, allow_incomplete=args.allow_incomplete,
            delivery_plan=str(args.delivery_plan) if args.delivery_plan else None,
            output_root=str(args.output_root) if args.output_root else None,
            legacy_evidence=args.legacy_readback, render_excel=args.render_excel, runtime=runtime,
            final_delivery=args.final_delivery,
            submission_authorization=str(args.submission_authorization) if args.submission_authorization else None,
            progress=lambda event: print(json.dumps(event, ensure_ascii=False), file=sys.stderr, flush=True)))
    elif args.command == 'batch':
        try:
            from batch_workflow import run_batch
        except ModuleNotFoundError as exc:
            if exc.name != 'batch_workflow':
                raise
            r = {'ok': False, 'state': 'batch_workflow_unavailable', 'error_code': 'batch_workflow_unavailable',
                 'error': '共享批次流程尚未接通；未执行财务动作', 'system_write': False}
        else:
            service = AssistantService(material_roots=args.material_root)
            r = reported('batch', args.phase, args.execute, getattr(service,'root',None), lambda: run_batch(service,
                          scenario=args.scenario, batch_index=str(args.batch_index), phase=args.phase,
                          sequences=args.sequences, tab_id=args.tab_id,
                          expected_userid=args.expected_userid, execute=args.execute,
                          allow_incomplete=args.allow_incomplete))
    else:
        # Windows PowerShell的UTF-8文件可带BOM；只在用户请求边界去除标记。
        from remote_call import read_request
        request = read_request(args.input)
        if args.bind_live:
            from live_bridge_binding import live_binding
            bound = live_binding(request)
            os.environ['REIMBURSEMENT_EDGE_BACKEND'] = bound['backend']
            os.environ['REIMBURSEMENT_EDGE_TAB_NAMESPACE'] = bound['tab_namespace']
            os.environ['REIMBURSEMENT_EDGE_WINDOW_ID'] = bound['window_id']
        service = AssistantService(material_roots=args.material_root)
        r = dispatch_request(service, request)
        if args.wait is not None:
            r = wait_for_job(service, request, r, args.wait)
        if args.bind_live and isinstance(r, dict):
            r['live_binding'] = bound
    if args.command == 'workflow' and r.get('report_path') and not args.full_output:
        # The complete immutable run report is already on disk. Avoid emitting
        # every source and native receipt twice into the caller's context/log.
        keep = {'schema','ok','state','scenario','phase','batch_index','execute','as_of_utc',
                'error','error_code','options','business_transport','case_id','filled_count','audit_passed_count','material_gap_count','partially_filled_count',
                'held_count','counts_scope','issues','recoveries','report_path','delivery_counts',
                'system_write_requested','approval_completed','payment_completed','pdf_exported','submitted_count','already_submitted_count','already_approved_count','already_paid_count','applicant_ready_count',
                'elapsed_seconds','run_elapsed_seconds','within_target','performance_verified','timing_complete','performance_target_seconds','reused_completed_run','live_rechecked','run_report','processed_count'}
        compact = {key:value for key,value in r.items() if key in keep}
        if r.get('approval'):compact['approval']={key:value for key,value in r['approval'].items()if key in keep and key!='results'}
        delivery = r.get('delivery', {})
        if delivery:
            compact['delivery'] = {key:delivery[key] for key in
                ['output_directory','progress_path','readable_summary','excel','merged_pdf','manifest','csv','exported_count','held_count'] if key in delivery}
        r = compact
    print(json.dumps(r, ensure_ascii=False, indent=2))
    report = r.get('run_report') if isinstance(r, dict) else None
    if report and report.get('executed'):
        # 真正办过事才按合同区分；状态查询和预览的退出码沿用原语义。
        for line in format_lines(report):
            print(line, file=sys.stderr, flush=True)
        return report['exit_code']
    return 0 if r.get('ok', r.get('ready', True)) else 2


if __name__ == '__main__':
    try: raise SystemExit(main())
    except (ValueError, OSError, KeyError, TypeError, RuntimeError, sqlite3.Error) as e:
        fallback = 'ledger_database_error' if isinstance(e, sqlite3.Error) else 'runtime_failure' if isinstance(e, RuntimeError) else 'invalid_request'
        report = getattr(e, 'run_report', None)
        print(json.dumps({'ok': False, 'error_code': getattr(e, 'code', fallback), 'error': str(e),
                          **({'run_report': report} if report else {})}, ensure_ascii=False))
        for line in format_lines(report) if report else []:
            print(line, file=sys.stderr, flush=True)
        raise SystemExit(report['exit_code'] if report else 2)
