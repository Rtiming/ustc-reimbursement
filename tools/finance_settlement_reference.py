"""把本人已支付参考单中的无税号单位身份冻结到本案，不继承原金额。"""
from copy import deepcopy
import hashlib
import re
from pathlib import Path


def original_payments(payments):
    """冻结配置的来源逐一验SHA，再还原与本案表单比较的公开字段。"""
    result = deepcopy(payments)
    for payment in result:
        proof = payment.pop('verified_non_taxpayer_reference', None)
        if proof is None:
            continue
        if (proof.get('schema') != 'ustc-paid-non-taxpayer-reference-v1'
            or proof.get('paid') is not True or proof.get('taxpayer_ord') != ''
            or not proof.get('current_sources')):
            raise ValueError('冻结的无税号来源证明不完整')
        for source in [proof['reference'], *proof['current_sources']]:
            path = Path(source['path'])
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != source['sha256']:
                raise ValueError('冻结的单位收款来源已变化')
    return result


def resolve(service, case_id, payments, expected_userid):
    result=deepcopy(payments)
    for payment in result:
        if 'verified_non_taxpayer_reference'in payment:
            raise ValueError('无税号参考证明只由正式来源校验器生成')
        binding=payment.get('non_taxpayer_reference')
        if binding is None:continue
        if(payment.get('mode')!='corporate_transfer' or not isinstance(binding,dict)
           or set(binding)!={'job_id','artifact_id'}):raise ValueError('单位无税号须明确本人已支付参考单')
        path,envelope,request=service._typed_case_artifact(case_id,binding['job_id'],binding['artifact_id'],'business',['reference-bill-read'])
        r=envelope.get('result',{})
        if(envelope.get('phase')!='script_completed' or r.get('ok')is not True or r.get('complete')is not True
           or r.get('reference_only')is not True or r.get('system_write')is not False
           or r.get('case_id')!=case_id or r.get('expected_userid')!=expected_userid
           or request.get('parameters',{}).get('domain')!='archive-summary'):
            raise ValueError('无税号参考须同案、同账号完整只读归档汇总')
        sections=[d['result']for d in r.get('domains',[])if d.get('domain')=='payments']
        if len(sections)!=1:raise ValueError('参考单缺完整支付域')
        read=sections[0];bill=read.get('bill',{})
        if(bill.get('t.status')!='30' or bill.get('t.lc_finish')!='T'
           or not bill.get('t.REQ_INFO','').startswith(expected_userid+'-')
           or bill.get('t.serial_no')!=r.get('serial')):raise ValueError('参考单必须属于本人且已支付完成')
        bank=payment['bank_name'].split('/',1)[-1];account=payment['bank_account'].replace(' ','')
        rows=[row for s in read.get('sections',[])if s.get('funcno')=='24'and s.get('kind')=='form'for row in s.get('rows',[])]
        matches=[row for row in rows if row.get('BANKSNAME')==payment['name'] and row.get('BANKACNT')==account
                 and re.fullmatch(r'\d{12}/.+',row.get('BANKNAME',''))and row['BANKNAME'].split('/',1)[-1]==bank
                 and row.get('TAXPAYER_ORD')=='' and row.get('IS_ENTRUST_BJ_LABORATORY')=='N']
        if len(matches)!=1:raise ValueError('参考单户名、账户、开户行或空税号不一致')
        # 当前票据/收据出处仍须在声明材料根内，不能只借一张历史单移用收款对象。
        if not payment.get('source_refs'):raise ValueError('当前单位收款缺本案材料来源')
        sources=[]
        for value in payment['source_refs']:
            p=service.material_path(value)
            if not p.is_file():raise ValueError('单位收款来源须为文件')
            sources.append({'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()})
        payment['verified_non_taxpayer_reference']={
            'schema':'ustc-paid-non-taxpayer-reference-v1','serial':r['serial'],
            'name':payment['name'],'account':account,'bank_name':matches[0]['BANKNAME'],
            'taxpayer_ord':'','paid':True,'reference':{'path':str(path),'sha256':hashlib.sha256(path.read_bytes()).hexdigest()},
            'current_sources':sources}
    return result
