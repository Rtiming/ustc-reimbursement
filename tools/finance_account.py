"""本机账号登记、旧案兼容及正式财务桥中的只读会话盘点。"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import socket
import sys
from urllib.parse import urlsplit

ROOT=Path(__file__).resolve().parents[1]
ACCOUNT_ID=re.compile(r'[A-Za-z0-9_.@+-]{2,128}')
USER_ID=re.compile(r'[A-Za-z0-9]{2,40}')


def config_path(workspace):
    return Path(workspace)/'data/finance_access.json'


@dataclass(frozen=True)
class AccountContext:
    account_id: str
    userid: str
    name: str | None = None
    roles: tuple = ()
    credential_reference: str | None = field(default=None,repr=False)
    sessions: tuple = ()
    modern: bool = True

    @classmethod
    def account(cls, configuration, account_id):
        values=configuration.get('accounts')
        if values is None:
            username=configuration.get('username')
            if account_id!=username or not ACCOUNT_ID.fullmatch(str(username or '')):
                raise ValueError('账号ID没有本机登记')
            return cls(username,username,credential_reference=configuration.get('credential_reference'),modern=False)
        if not isinstance(values,dict) or not ACCOUNT_ID.fullmatch(str(account_id or '')) or account_id not in values:
            raise ValueError('账号ID没有本机登记')
        account=values[account_id]
        if not isinstance(account,dict) or set(account)-{'userid','name','roles','credential_reference','sessions'}:
            raise ValueError('账号登记字段无效')
        userid=account.get('userid',account_id)
        roles=account.get('roles',[])
        sessions=account.get('sessions',[])
        if (not isinstance(userid,str) or not USER_ID.fullmatch(userid) or not isinstance(roles,list)
                or not all(isinstance(value,str) and value.strip() for value in roles)
                or not isinstance(sessions,list) or not all(isinstance(value,dict)
                and set(value)=={'device','tab_id'} and isinstance(value['device'],str)
                and re.fullmatch(r'\d+',str(value['tab_id'])) for value in sessions)):
            raise ValueError('账号身份、角色或会话登记无效')
        name=account.get('name')
        reference=account.get('credential_reference')
        if ((name is not None and not isinstance(name,str))
                or (reference is not None and (not isinstance(reference,str) or not reference.strip()))):
            raise ValueError('账号姓名或凭据引用无效')
        return cls(account_id,userid,name,tuple(roles),reference,tuple(sessions))

    def bind(self, explicit=None):
        if explicit not in (None,'',self.userid):
            raise ValueError('明确账号与本案登记不同')
        return self.userid


def read_configuration(workspace):
    path=config_path(workspace)
    if not path.is_file():return {}
    value=json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(value,dict):
        raise ValueError('本机财务账号配置须JSON对象')
    return value


def configured_account(workspace=ROOT, account_id=None):
    config=read_configuration(workspace)
    selected=account_id or config.get('default_account_id') or config.get('username')
    return AccountContext.account(config,selected) if selected else None


def case_account(workspace, operator, case, form):
    declared={value for value in (operator.get('account_id'),case.get('account_id')) if value}
    if len(declared)>1:
        raise ValueError('案件入口与案件登记的账号ID不一致')
    if declared:
        account=configured_account(workspace,declared.pop())
        account.bind(form.get('expected_userid'))
        return account
    old=form.get('expected_userid')
    return AccountContext(old,old,modern=False) if isinstance(old,str) and USER_ID.fullmatch(old) else None


def raw_case_account(workspace, case_id):
    if not case_id:return None
    from assistant_api import AssistantService
    service=AssistantService(workspace=workspace)
    return service.account_context(case_id)


def credentials(workspace=ROOT, account_id=None):
    from credential_provider import configuration, validate_configuration
    path=config_path(workspace)
    if not path.is_file():raise ValueError('credential_reference_required')
    config=read_configuration(workspace)
    if 'accounts' not in config:
        return configuration(path)
    account=configured_account(workspace,account_id)
    if not account or not account.credential_reference:
        raise ValueError('credential_reference_required')
    provider={key:config[key] for key in ('credential_backend','credential_cli','credential_config','credential_command') if key in config}
    provider.update(username=account.userid,credential_reference=account.credential_reference,secret_values_in_project=False)
    canonical=json.dumps(provider,sort_keys=True).encode()
    return validate_configuration(provider,canonical)


def access_settings(workspace, case_id=None):
    config=read_configuration(workspace)
    if 'accounts' not in config:
        return config
    account=raw_case_account(workspace,case_id) if case_id else configured_account(workspace)
    if account and account.credential_reference:
        return credentials(workspace,account.account_id)[0]
    return {}


SYS_ABC = re.compile(rb'^(    <div id="sys_abc" style="display: none">\r?\n      )[A-Za-z0-9]{3,32}(\r?\n    </div>\r?$)', re.M)


def normalize_hidden_account(source):
    normalized,count=SYS_ABC.subn(rb'\g<1>{{YBX_ACCOUNT}}\g<2>',source)
    if count!=1:raise ValueError('原文缺少唯一sys_abc账号块')
    return normalized


def select_reusable(tabs, account):
    """只选择现场读到的同账号已登录标签。设备登记只用于同账号排序。"""
    matches=[tab for tab in tabs if tab['reusable'] and tab['userid']==account.userid]
    preferred={(item['device'],str(item['tab_id']))for item in account.sessions}
    return next((tab for tab in matches if (tab['device'],tab['tab_id'])in preferred),matches[0] if matches else None)


def classify_page(address):
    url = urlsplit(address)
    path = re.sub(r';jsessionid=[^/]+', '', url.path, flags=re.I)
    if url.hostname == 'id.ustc.edu.cn' and path == '/cas/login':
        return 'cas'
    if url.hostname == 'cwzh.ustc.edu.cn':
        return {'/YBX/main.jsp': 'finance', '/YBX/login.html': 'finance-login',
                '/WFManager/home2.jsp': 'finance-portal',
                '/WF_CWQ/main2.jsp': 'project-query'}.get(path, 'other')
    return 'other'


def inspect_sessions(workspace, account=None, *, snapshot=None, verify_backend=False):
    from finance_backend import backend
    from edge_runtime import browser_lock
    if backend()!='edge_native_messaging':
        raise ValueError('会话盘点须使用正式Native Messaging财务桥')
    if sys.platform=='win32':
        import windows_edge_bridge as bridge
    else:
        import mac_edge_bridge as bridge
    from finance_backend_health import health_script
    expression=(ROOT/'tools/finance_account.js').read_text(encoding='utf-8')
    expression='(()=>{'+expression+'\nreturn JSON.stringify(ReimbursementAccount.session());})()'
    device=socket.gethostname().split('.')[0].lower()
    rows=[]
    with browser_lock():
        inventory=snapshot if snapshot is not None else bridge.inventory()
        for item in inventory.get('session_tabs', inventory['tabs']):
            path=urlsplit(item.get('path') or item.get('url') or '')
            host=path.hostname
            if host not in {'cwzh.ustc.edu.cn','id.ustc.edu.cn'}:continue
            tab=str(item['tab_id'])
            frozen,discarded=item.get('frozen'),item.get('discarded')
            kind=classify_page(path.geturl())
            row={'device':device,'tab_id':tab,'window_id':str(item['window_id']),'page_type':kind,'userid':None,
                 'frozen':frozen,'discarded':discarded,'reusable':False,'identity_verified':False}
            if verify_backend:
                row.update((key,item.get(key)) for key in ('path','active','foreground','loading','finance_scope'))
            if not frozen and not discarded and not item.get('loading') and item.get('finance_scope', True):
                binding={}
                if sys.platform=='darwin':
                    binding={'tab_id_namespace':inventory['tab_id_namespace'],'expected_window_id':row['window_id']}
                elif verify_backend:
                    binding={'expected_window_id':row['window_id'],'expected_epoch':inventory['epoch']}
                try:
                    value=bridge.evaluate(expression,tab,access=True,**binding)
                    value=json.loads(value) if isinstance(value,str) else value
                    actual_path=value.get('path')
                    if isinstance(actual_path,str):
                        current_kind=classify_page(actual_path)
                        if current_kind!=kind or actual_path!=f'{path.scheme}://{path.netloc}{path.path}':
                            # 内容在原生盘点与探针之间变了，按实际页显示，关页留待新盘点。
                            row.update(page_type=current_kind, loading=True)
                            if verify_backend:
                                row['path']=actual_path
                        kind=current_kind
                    observed=value.get('userid')
                    if (value.get('page_type')==kind and isinstance(observed,str) and USER_ID.fullmatch(observed)):
                        row['userid']=observed
                        row['identity_verified']=value.get('identity_verified') is True
                        row['serial']=value.get('serial')
                        row['reusable']=(kind=='finance' and row['identity_verified'] and not row.get('loading')
                                         and frozen is False and discarded is False)
                        if verify_backend and row['reusable']:
                            row['reusable']=False
                            health=json.loads(bridge.evaluate(health_script(observed),tab,access=True,timeout=8,**binding))
                            row.update(http_status=health.get('http_status'),backend_state=health.get('state'))
                            row['reusable']=(frozen is False and discarded is False
                                and health.get('state')=='native_backend_ready'
                                and health.get('identity_verified') is True
                                and health.get('backend_verified') is True
                                and health.get('system_write') is False)
                except (RuntimeError,ValueError,TypeError,TimeoutError) as exc:
                    row['read_error']=type(exc).__name__
                    try:
                        target = bridge.tab_origin(tab, **binding) if sys.platform=='darwin' else bridge.tab_origin(tab)
                        actual = target['origin']+target['pathname']
                    except (RuntimeError, ValueError, KeyError, TimeoutError):
                        pass
                    else:
                        if actual != f'{path.scheme}://{path.netloc}{path.path}':
                            row.update(page_type=classify_page(actual), loading=True, reusable=False,
                                       identity_verified=False, userid=None)
                            if verify_backend:
                                row['path']=actual
            if row['page_type']=='finance-portal':
                row['login_status']='verified' if row['identity_verified'] else 'unverified'
            rows.append(row)
    chosen=select_reusable(rows,account) if account else None
    return {'ok':True,'action':'access-sessions','device':device,'tabs':rows,
            'selected_tab_id':chosen['tab_id'] if chosen else None,'system_write':False}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['sessions','portal'])
    parser.add_argument('--workspace',type=Path,default=ROOT)
    parser.add_argument('--case-id');parser.add_argument('--output',type=Path)
    parser.add_argument('--tidy',action='store_true',help='静默整理失效会话并按需登录')
    parser.add_argument('--expected-userid',help='会话整理目标学校账号')
    parser.add_argument('--request-id',help=argparse.SUPPRESS)
    parser.add_argument('--entry');parser.add_argument('--tab-id')
    parser.add_argument('--execute',action='store_true')
    return run_cli(parser.parse_args(),parser)


def assert_worker_lease(service):
    from assistant_files import read_json
    lock=read_json(service.root/'.local/assistant_locks/browser.lock')
    lease=os.environ.get('REIMBURSEMENT_SESSION_TIDY_LEASE')
    if not lease or lease!=lock.get('lock_id') or lock.get('retain_for_recovery'):
        raise ValueError('没有本次正式worker的浏览器锁')


def run_cli(args, parser):
    if sys.platform=='darwin':
        os.environ.setdefault('REIMBURSEMENT_EDGE_BACKEND','edge_native_messaging')
    if args.action=='portal':
        from assistant_api import AssistantService
        from finance_page_contracts import portal_contract
        from finance_session_tidy import portal_entry, target_account
        if (args.tidy or not args.case_id or not args.entry or not args.output
                or not re.fullmatch(r'\d+',args.tab_id or '')):
            parser.error('portal须指定案件、原门户标签、入口名称及新回执路径')
        portal_contract(args.entry)
        service=AssistantService(args.workspace)
        account=target_account(service,args.case_id,args.expected_userid)
        def run():
            return portal_entry(service,account,args.output,case_id=args.case_id,tab_id=args.tab_id,
                                name=args.entry,navigate=args.execute)
        if args.request_id:
            assert_worker_lease(service)
            value=run()
        else:
            with service.mutex(args.case_id,wait=3,browser=True):
                value=run()
        print(json.dumps({**value,'receipt':str(args.output)},ensure_ascii=False))
        return 0 if value['ok'] else 2
    if any(getattr(args,k,None) for k in ('entry','tab_id','execute')):
        parser.error('入口名称、标签及执行开关仅用于portal')
    if args.tidy:
        from assistant_api import AssistantService
        from finance_session_tidy import MAINTENANCE_CASE, target_account, tidy
        import uuid
        service=AssistantService(args.workspace)
        account=target_account(service,args.case_id,args.expected_userid)
        output=args.output or service.root/'.local/finance-session-tidy'/('tidy-'+uuid.uuid4().hex+'.json')
        if args.request_id:
            assert_worker_lease(service)
            value=tidy(service,account,output,case_id=args.case_id)
        else:
            with service.mutex(args.case_id or MAINTENANCE_CASE,wait=3,browser=True):
                value=tidy(service,account,output,case_id=args.case_id)
        value['receipt']=str(output)
        print(json.dumps(value,ensure_ascii=False))
        return 0 if value['ok'] else 2
    if args.request_id:
        parser.error('请求参数仅用于--tidy')
    if args.expected_userid:
        from assistant_api import AssistantService
        from finance_session_tidy import target_account
        account=target_account(AssistantService(args.workspace),args.case_id,args.expected_userid)
    else:
        account=raw_case_account(args.workspace,args.case_id) if args.case_id else configured_account(args.workspace)
    value=inspect_sessions(args.workspace,account)
    if args.output:
        from assistant_files import atomic_json
        atomic_json(args.output,value)
    print(json.dumps(value,ensure_ascii=False))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
