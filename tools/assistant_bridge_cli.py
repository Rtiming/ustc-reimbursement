"""assistant.py bridge子命令：浏览器扩展桥的安装、诊断与救援，各动作参数在这里校验。"""
import json
import sys


def run(args, ap):
    # Windows接线（状态、交互安装及原安装结果）统一由bridge_service负责；Mac仍走下方原setup/救援入口。
    if args.action == 'installation-result' or (sys.platform == 'win32' and args.action in {'status', 'prepare', 'install'}):
        if args.python or args.channel != 'stable':
            ap.error('Windows接线入口不接受--python或非stable通道')
        if args.phase or args.output or args.tab_id or args.window_id or args.reason:
            ap.error('接线入口不接受财务标签或恢复参数')
        from bridge_service import run as bridge_action
        return bridge_action(args.action, args.execute, args.request_id, args.expected_registration_sha256)
    if args.action == 'inventory':
        if args.python: ap.error('inventory不接受--python')
        if args.phase or args.output or args.tab_id or args.window_id or args.reason: ap.error('inventory不接受recover参数')
        if sys.platform == 'win32':
            from windows_edge_bridge import inventory
        else:
            from mac_edge_bridge import inventory
        r = inventory()
    elif args.action in {'tab-close', 'ping'}:
        if args.python or args.channel != 'stable': ap.error('救援操作不接受--python或非stable通道')
        if args.phase or args.reason: ap.error('救援操作不接受--phase/--reason')
        import mac_edge_bridge as rescue_bridge
        if args.action == 'ping':
            if args.tab_id or args.window_id or args.output: ap.error('ping不接受标签/输出参数')
            r = rescue_bridge.ping()
        else:
            if not args.tab_id or not args.window_id: ap.error('tab-close须给--tab-id与--window-id')
            current = rescue_bridge.status()
            if current.get('ready') is not True: ap.error('扩展未就绪；不关标签')
            r = rescue_bridge.close_tab(args.tab_id,
                                        tab_id_namespace=current['tab_id_namespace'],
                                        expected_window_id=args.window_id)
            r = {**r, 'epoch': current['epoch']}
    elif args.action == 'relocate-frozen':
        if args.python or args.phase or args.reason or args.channel!='stable' or not args.tab_id or not args.window_id or not args.output:
            ap.error('relocate-frozen须给原工作页--tab-id、--window-id及新--output回执')
        if args.output.exists():ap.error('已有迁移回执，先读原回执和inventory，不重复迁移')
        from mac_edge_bridge import status, inventory, relocate_finance_tab, frozen_relocation_options
        from assistant_api import atomic_json
        current=status()
        observed=inventory()
        if observed['tab_id_namespace']!=current['tab_id_namespace']:ap.error('盘点期间连接身份变化，未迁移')
        options=frozen_relocation_options(observed,args.tab_id,args.window_id)
        # 不等候工作页属于扩展已登记的 access 页面，移动前仍核对同一窗口和标签。
        if any(tab['tab_id'] == args.tab_id and tab['window_id'] == args.window_id and
               tab['path'] in {'https://cwzh.ustc.edu.cn/WF_YB4_6/main.jsp',
                               'https://cwzh.ustc.edu.cn/WF_YB4_6/login.html'} for tab in observed['tabs']):
            options['allow_access'] = True
        args.output.parent.mkdir(parents=True,exist_ok=True)
        with args.output.open('x',encoding='utf-8') as intent:
            json.dump({'state':'relocation_requested','tab_id':args.tab_id,'old_window_id':args.window_id,'epoch':current['epoch'],'selection_binding':options,'business_replayed':False},intent)
        r=relocate_finance_tab(args.tab_id,tab_id_namespace=current['tab_id_namespace'],expected_window_id=args.window_id,**options)
        atomic_json(args.output,r)
    elif args.action == 'new-window':
        if args.python or args.phase or args.tab_id or args.window_id or args.reason or args.channel!='stable':ap.error('new-window只新开固定后台财务窗口，不接页面地址或旧窗口')
        from mac_edge_bridge import new_finance_window
        r=new_finance_window()
    elif args.action == 'reopen':
        if args.python or args.channel != 'stable': ap.error('reopen不接受--python或非stable通道')
        if args.phase or args.reason: ap.error('reopen不接受--phase/--reason')
        import mac_edge_bridge as rescue_bridge
        r = rescue_bridge.reopen_page(close_tab_id=args.tab_id, window_id=args.window_id)
    elif args.action == 'update':
        if args.python or args.channel!='stable' or args.tab_id or args.window_id or args.reason:
            ap.error('update只接受phase和output；固定更新本项目已登记扩展')
        from mac_bridge_update import apply,check,verify
        phase=args.phase or 'check'
        if phase=='check':r=check(args.installed_review)
        elif phase=='auto' and args.output:r=apply(args.output,args.installed_review)
        elif phase=='verify' and args.output and not args.installed_review:r=verify(args.output)
        else:ap.error('update使用check，或auto/verify并提供output')
    elif args.action == 'recover':
        if args.python or args.channel != 'stable': ap.error('recover不接受--python或非stable通道')
        if not args.output: ap.error('recover须给--output绝对回执路径')
        from mac_bridge_recover import auto, check, sweep, verify
        phase = args.phase or 'check'
        if phase == 'check' and (args.tab_id or args.window_id):
            ap.error('check不接标签/窗口参数')
        if phase == 'auto':
            r = auto(args.output, tab_id=args.tab_id, expected_window_id=args.window_id,
                     reason=args.reason)
        elif phase == 'sweep':
            if args.tab_id or args.window_id: ap.error('sweep不接标签/窗口参数')
            r = sweep(args.output)
        elif phase == 'verify':
            r = verify(args.output, tab_id=args.tab_id, expected_window_id=args.window_id)
        else:
            r = check(args.output)
    else:
        if args.phase or args.output or args.tab_id or args.window_id or args.reason: ap.error('此动作不接受recover参数')
        from mac_bridge_setup import prepare, install, capabilities, diagnose, finalize_normal_launcher
        if args.action in ['status','diagnose','finalize-normal-launcher']:
            if args.python: ap.error('此动作不接受--python')
            r = {'status':capabilities,'diagnose':diagnose,
                 'finalize-normal-launcher':finalize_normal_launcher}[args.action](channel=args.channel)
        else:
            r = {'prepare':prepare,'install':install}[args.action](channel=args.channel,
                python_executable=str(args.python) if args.python else None)
    return r
