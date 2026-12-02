"""学校固定页面契约的静默只读检查、差异留证和本地换版。"""
from __future__ import annotations

import argparse
import base64
from contextlib import nullcontext
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import uuid

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = 'ustc-page-contract-check-v1'
SHA = re.compile(r'[a-f0-9]{64}')

# 每个外部定义沿用实际适配器的窗口/函数号和投影口径。
WINDOWS = {
    'amount': {'definition_sha256':'282', 'main_definition_sha256':'41', 'branch_definition_sha256':'276'},
    'applicant': {'applicant_definition_sha256':'76','verification_definition_sha256':'1160','list_definition_sha256':'74'},
    'cancel': {'definition_sha256':'70'}, 'categories': {'definition_sha256':'213'},
    'corporate': {'definition_sha256':'56'}, 'details': {'list_definition_sha256':'70','details_definition_sha256':'69'},
    'payments': {'draft_context_contract.definition_sha256':'70'},
    'remuneration': {'definition_sha256':'198','person_definition_sha256':'199'},
    'returned': {'definition_sha256':'70'}, 'split': {'category_sha256':'213','definition_sha256':'1437'},
    'travel': {'airport_definition_sha256':'325'},
    'workflow': {'definition_sha256':'41','promise_definition_sha256':'512',
                 'department_definition_sha256':'1166','applicant_definition_sha256':'76'},
}
APPLICANT_CALLBACKS = {
    'verification_guard':'before_sp_yzm','agreement_guard':'before_lc_agree','reject_guard':'before_lc_reject',
    'page_open_external':'jQuery.page.openExternal','verification_callback':'yzm_jy_1362',
    'context_set_data':'jQuery.UC.setData','generate_command':'jQuery.page.btn.generateCmd',
    'open_sign':'jQuery.openSign','pdf_compensation':'lcpdf_blnew','button_engine':'jQuery.button.btnClickFunc',
    'after_lc_agree':'after_lc_agree','after_lc_agree_bxpdf':'after_lc_agree_bxpdf',
}
PRINT_FIELDS = {
    ('submission', 'shell_sha256'): ('print','bx_frame_print.jsp'),
    ('submission', 'inner_sha256'): ('print','bx_dtl.jsp'),
    ('details', 'outer_template_sha256'): ('print','bx_pdf_mx.jsp'),
    ('details', 'shell_inline_scripts_sha256'): ('print-inline','pdf_print.jsp'),
}


def contract_path(module):
    if not isinstance(module,str) or not re.fullmatch(r'[a-z_]+',module):
        raise ValueError('须使用固定财务模块名')
    path = ROOT/'data'/f'finance_{module}_contract.json'
    if not path.is_file():
        raise ValueError('未知财务页面契约模块：'+module)
    return path


def read(path):
    return json.loads(Path(path).read_bytes())


def portal_contract(name):
    contract = read(contract_path('portal'))
    entry = contract['entries'].get(name) if isinstance(name, str) else None
    if not entry or entry['status'] != 'enabled':
        raise ValueError('门户入口尚不可用：'+str(name))
    return {'origin': contract['origin'], 'path': contract['path'], 'entry': entry}


def portal_source(name, *, navigate, expected_userid=None):
    config = {**portal_contract(name), 'navigate': navigate, 'expected_userid': expected_userid}
    javascript = (ROOT/'tools/finance_page_contract.js').read_text(encoding='utf-8')
    _, declaration, body = javascript.partition('function reimbursementPortalContract(')
    source = declaration + body
    return ('(()=>{'+source+'\nreturn JSON.stringify(reimbursementPortalContract('
            +json.dumps(config, ensure_ascii=False)+'));})()')


def fingerprints(contract, parent=''):
    for field, value in contract.items():
        if field in {'history','normalizers'}:
            continue
        key = parent+field
        if isinstance(value, str) and SHA.fullmatch(value):
            yield key,value
        elif isinstance(value,dict):
            yield from fingerprints(value,key+'.')


def origin(module, field, contract):
    if field in WINDOWS.get(module,{}):
        return 'definition',WINDOWS[module][field]
    if field=='definition_sha256' and 'winno' in contract:
        return 'definition',contract['winno']
    if (module,field) in PRINT_FIELDS:
        return PRINT_FIELDS[module,field]
    if module=='applicant' and field.removesuffix('_sha256') in APPLICANT_CALLBACKS:
        return 'callback',APPLICANT_CALLBACKS[field.removesuffix('_sha256')]
    group,_,key=field.partition('.')
    if module=='retry' and group=='grids':
        return 'definition',contract['grids'][key.split('.')[0]]['winno']
    if module=='supplement' and group=='definitions':
        return 'definition',key
    if group in {'callbacks','ocr_callbacks'}:
        if module=='details':
            return 'static-callback',key
        return 'callback','jQuery.I.callInterface' if key=='callInterface' else key
    if field=='native_serializer_sha256':
        return 'callback','jQuery.page.btn.generateCmd'
    if field=='multirows_decoder_sha256':
        return 'callback','jQuery.Q.loadMultiRows'
    if module=='create' and field=='template_sha256':
        return 'form',contract['template_filename']
    if module=='upload' and field=='upload_plugin_sha256':
        return 'plugin','uploadFile/jquery.uploadifive.js'
    if field in {'query_sha256','query_definition_sha256'}:
        return 'grid','80' if module=='corporate' else '793'
    return 'context',None


def entries(module, contract):
    normalizers=contract['normalizers']
    checks=[]
    for field,expected in fingerprints(contract):
        kind,value=origin(module,field,contract)
        rules=normalizers.get(field,[])
        if rules not in ([],['sys_abc_account_v1']):
            raise ValueError('未支持的规范化器：'+field)
        checks.append(dict(module=module,field=field,kind=kind,value=value,expected=expected,normalizers=rules))
    if not checks or set(normalizers)-{entry['field'] for entry in checks}:
        raise ValueError('契约指纹字段或规范化声明缺失：'+module)
    return checks


def normalized_sha(raw, normalizers):
    from finance_account import normalize_hidden_account
    for name in normalizers:
        if name!='sys_abc_account_v1':
            raise ValueError('未支持的规范化器')
        raw=normalize_hidden_account(raw)
    return sha256(raw).hexdigest()


def write_private(path, raw):
    with path.open('xb') as stream:
        path.chmod(0o600)
        stream.write(raw)


def write_json(path, value):
    write_private(path,(json.dumps(value,ensure_ascii=False,indent=2)+'\n').encode())


def run_browser(service, script, output, tab_id):
    from platform_runtime import file_lock
    runtime_lock=service.root/'.local/edge-runtime.lock'
    code_lock=ROOT/'.local/edge-runtime.lock'
    shared=nullcontext() if code_lock.resolve()==runtime_lock.resolve() else file_lock(runtime_lock,
        busy_message='财务桥仍有原操作运行，等待后再检查契约')
    with shared:
        completed=subprocess.run([service.python,str(ROOT/'tools/edge_runtime.py'),str(script),'--output',str(output),
            '--tab-id',tab_id,'--quiet','--operation-kind','read','--timeout','60'],capture_output=True,text=True,check=False)
    if completed.returncode and not output.is_file():
        raise ValueError(completed.stderr.strip() or '财务契约检查未取得桥回执')
    return read(output)


def check(service, case_id, tab_id, expected_userid, module=None):
    from assistant_api import read_json
    if case_id and hasattr(service,'account_context'):
        account=service.account_context(case_id)
        if account and account.modern:expected_userid=account.bind(expected_userid)
    if not isinstance(tab_id,str) or not re.fullmatch(r'\d+',tab_id):
        raise ValueError('契约只读核对须给明确的已登录标签')
    if not isinstance(expected_userid,str) or not re.fullmatch(r'[A-Za-z0-9]{2,40}',expected_userid):
        raise ValueError('契约只读核对须给当前账号')
    now=datetime.now(timezone.utc)
    check_id=uuid.uuid4().hex
    work=service.root/'.local/page-contract-checks'/check_id
    if case_id:
        bundle,paths=service.resolve(case_id)
        form=read_json(paths['form'])
        if form.get('expected_userid') not in (None,'',expected_userid):
            raise ValueError('当前标签账号须与原案匹配')
        drift=bundle.parent/'receipts'/('page-drift-'+now.date().isoformat())
    else:
        drift=service.root/'.local/page-drift'/now.date().isoformat()
    selected=[contract_path(module)] if module else sorted((ROOT/'data').glob('finance_*_contract.json'))
    registered={}
    for path in selected:
        name=path.name.removeprefix('finance_').removesuffix('_contract.json')
        if name=='portal':
            if module:
                raise ValueError('门户路由用 access portal --entry 名称 只读核对')
            continue
        for row in entries(name,read(path)):
            registered[name,row['field']]=row
    work.mkdir(mode=0o700,parents=True)
    script,receipt=work/'check.js',work/'browser.json'
    source='\n'.join((ROOT/'tools'/name).read_text() for name in ('finance_account.js','finance_page_contract.js','finance_http.js'))
    config={'expected_userid':expected_userid,'entries':list(registered.values())}
    write_private(script,('(async()=>{\n'+source+'\nreturn await reimbursementPageContractInspect('+
        json.dumps(config,ensure_ascii=False)+');\n})()').encode())
    envelope=run_browser(service,script,receipt,tab_id)
    body=envelope.get('result',{})
    if receipt.exists():
        receipt.chmod(0o600)
    if (envelope.get('phase')!='script_completed' or body.get('ok') is not True
            or body.get('expected_userid')!=expected_userid or body.get('system_write') is not False):
        return {'ok':False,'check_id':check_id,'system_write':False,'error':body.get('error','契约检查缺可核回执'),
                'receipt':str(receipt),'modules':[]}
    observed={}
    for item in body['items']:
        key=item['module'],item['field']
        if key not in registered or key in observed or item.get('expected')!=registered[key]['expected']:
            raise ValueError('契约检查回执范围或固定SHA有变化')
        observed[key]=item
    if observed.keys()!=registered.keys():
        raise ValueError('契约检查回执缺模块字段')
    modules={}
    for key,item in observed.items():
        fields=modules.setdefault(key[0],[])
        item=dict(item)
        if item['status']=='changed':
            if 'raw' in item:
                raw=item.pop('raw').encode()
            else:
                raw=base64.b64decode(item.pop('raw_base64'),validate=True)
            if sha256(raw).hexdigest()!=item['raw_sha256']:
                raise ValueError('页面差异原字节SHA变化')
            folder=drift/key[0]
            folder.mkdir(mode=0o700,parents=True,exist_ok=True)
            evidence=folder/(check_id+'-'+key[1]+('.bin' if item['kind']=='plugin' else '.txt'))
            write_private(evidence,raw)
            item['evidence']=str(evidence)
            if 'fingerprint_input' in item:
                projection=item.pop('fingerprint_input').encode()
                if sha256(projection).hexdigest()!=item['fingerprint_input_sha256']:
                    raise ValueError('页面指纹投影SHA变化')
                fingerprint_path=evidence.with_suffix('.fingerprint.txt')
                write_private(fingerprint_path,projection)
                item['fingerprint_evidence']=str(fingerprint_path)
        fields.append(item)
    report={'schema':SCHEMA,'ok':True,'check_id':check_id,'case_id':case_id,'tab_id':tab_id,
        'expected_userid':expected_userid,'system_write':False,'business_transport':'native_http',
        'at_utc':now.isoformat(),'page':body['page'],'receipt':str(receipt),'modules':[
          {'module':name,'status':'changed' if any(x['status']=='changed' for x in fields) else
           'unavailable' if any(x['status']=='unavailable' for x in fields) else 'same','fields':fields}
          for name,fields in modules.items()]}
    write_json(work/'result.json',report)
    return report


def repin(service, module, check_id, field, classification, conclusion):
    from platform_runtime import file_lock
    if not isinstance(check_id,str) or not re.fullmatch(r'[a-f0-9]{32}',check_id):
        raise ValueError('换版须给出固定契约检查编号')
    if classification not in {'写法变化','逻辑变化'} or not isinstance(conclusion,str) or not conclusion.strip():
        raise ValueError('换版须明确变化分级和比对结论')
    report=read(service.root/'.local/page-contract-checks'/check_id/'result.json')
    if report.get('schema')!=SCHEMA or report.get('check_id')!=check_id or report.get('ok') is not True:
        raise ValueError('换版须成功的正式检查')
    rows=[item for group in report['modules'] if group['module']==module for item in group['fields']
          if item['field']==field and item['status']=='changed']
    if len(rows)!=1:
        raise ValueError('换版须对应单个已留证的变化字段')
    item=rows[0]
    evidence=Path(item['evidence']).resolve()
    if not evidence.is_relative_to(service.root) or not evidence.name.startswith(check_id+'-'):
        raise ValueError('换版原文路径未登记')
    raw=evidence.read_bytes()
    if sha256(raw).hexdigest()!=item['raw_sha256']:
        raise ValueError('换版原文的SHA不符')
    if 'fingerprint_evidence' in item:
        fingerprint_path=Path(item['fingerprint_evidence']).resolve()
        if fingerprint_path!=evidence.with_suffix('.fingerprint.txt'):
            raise ValueError('指纹投影路径未登记')
        raw=fingerprint_path.read_bytes()
        if sha256(raw).hexdigest()!=item['fingerprint_input_sha256']:
            raise ValueError('换版指纹投影SHA不符')
    path=contract_path(module)
    lock=service.root/'.local/page-contract-repin.lock'
    with file_lock(lock,busy_message='页面契约正在换版'):
        contract=read(path)
        if dict(fingerprints(contract)).get(field)!=item['expected']:
            raise ValueError('用新契约重新检查后再换版')
        changed=normalized_sha(raw,contract['normalizers'].get(field,[]))
        if changed!=item.get('actual') or changed==item['expected']:
            raise ValueError('换版没有可复核的新SHA')
        target=contract
        parts=field.split('.')
        for key in parts[:-1]:
            target=target[key]
        target[parts[-1]]=changed
        contract['history'].append({'date':datetime.now(timezone.utc).date().isoformat(),'field':field,
            'previous_sha256':item['expected'],'new_sha256':changed,'classification':classification,
            'comparison':conclusion.strip(),'raw_sha256':item['raw_sha256']})
        from assistant_api import atomic_json
        atomic_json(path,contract)
    return {'ok':True,'module':module,'field':field,'sha256':changed,'system_write':False,'contract':str(path)}


def main():
    from assistant_api import AssistantService
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace',type=Path,default=ROOT)
    actions=parser.add_subparsers(dest='action',required=True)
    inspect=actions.add_parser('check')
    inspect.add_argument('--case-id');inspect.add_argument('--tab-id',required=True)
    inspect.add_argument('--expected-userid',required=True);inspect.add_argument('--module')
    update=actions.add_parser('repin')
    update.add_argument('module');update.add_argument('--check-id',required=True);update.add_argument('--field',required=True)
    update.add_argument('--classification',required=True);update.add_argument('--conclusion',required=True)
    args=parser.parse_args()
    service=AssistantService(workspace=args.workspace)
    result=check(service,args.case_id,args.tab_id,args.expected_userid,args.module) if args.action=='check' else (
        repin(service,args.module,args.check_id,args.field,args.classification,args.conclusion))
    print(json.dumps(result,ensure_ascii=False))
    return 0 if result['ok'] else 2


if __name__=='__main__':
    raise SystemExit(main())
